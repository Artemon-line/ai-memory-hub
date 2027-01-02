from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar, Token
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol, Sequence, TypeVar
from uuid import NAMESPACE_URL, uuid4, uuid5

from memory.advanced_memory import (
    MemoryScoringSignals,
    MemoryScoringWeights,
    advanced_relevance_boost,
    extract_memory_graph,
)
from memory.backend.contracts import VectorDateRange, VectorSearchFilters
from memory.backend.dry_run import DryRunMetadataStore, DryRunVectorStore
from memory.backend.errors import (
    ConcurrentAppendError,
    SchemaVersionError,
    VectorDimensionError,
)
from memory.backend.log_safety import redact_secrets
from memory.backend.metadata_store import (
    LOCAL_DEFAULT_PROJECT_ID,
    PROJECT_ROLE_READER,
    PROJECT_ROLE_WRITER,
    IndexChunkField,
    IndexChunkIdentitySet,
    IndexState,
    MetadataField,
    SQLiteMetadataStore,
    _default_project_id,
    _validate_owner_id,
    _validate_project_id,
    index_chunk_ids_by_chunk_index,
)
from memory.backend.mongodb_metadata_store import MongoDBMetadataStore
from memory.backend.postgres_metadata_store import PostgresMetadataStore
from memory.backend.vector_store import (
    ChromaDBVectorStore,
    ElasticsearchVectorStore,
    InMemoryVectorStore,
    LanceDBVectorStore,
    MilvusVectorStore,
    MongoDBAtlasVectorStore,
    OpenSearchVectorStore,
    PGVectorStore,
    PineconeVectorStore,
    QdrantVectorStore,
    RedisVectorStore,
    TurbopufferVectorStore,
    TypesenseVectorStore,
    VespaVectorStore,
    WeaviateVectorStore,
)
from memory.config import HubConfig, ensure_token_hash_secret, load_config, parse_config
from memory.ingestion.fact_timeline import (
    FactField,
    FactTimelineProjector,
    MemoryField,
    temporal_fact_source_metadata,
)
from memory.ingestion.fact_validation import (
    ExternalFactCandidate,
    classify_assertion,
    extraction_public_fields,
    validate_fact_candidate,
)
from memory.ingestion.handoff_models import (
    HandoffChangedFile,
    HandoffCitation,
    HandoffClaim,
    HandoffCommand,
    HandoffPacket,
    HandoffResumeHint,
    HandoffStatus,
)
from memory.ingestion.imported_session import (
    IMPORTED_SESSION_IDENTITY_KEY,
    stamp_imported_session_identity,
)
from memory.ingestion.query_planning import (
    RetrievalIntent,
    RetrievalQueryPlan,
    plan_retrieval_query,
)
from memory.ingestion.retrieval_ranking import SemanticReranker, rank_candidate_lists
from memory.ingestion.summary_models import (
    GeneratedSummary,
    GeneratedSummaryProvenance,
    SummaryBasis,
    SummaryProvenanceStatus,
    SummaryType,
)
from memory.ingestion.thread_models import (
    HandoffProvenanceKey,
    SearchResultMode,
    ThreadMetadataKey,
    ThreadResultKey,
    handoff_provenance_from_mapping,
    result_mode_error_message,
    result_mode_values,
    thread_metadata_from_mapping,
)
from memory.ingestion.tokenizer import (
    count_tokens,
    split_token_windows,
    tokenizer_used,
    truncate_to_tokens,
)
from memory.ingestion.validate import (
    SCHEMA_PATH,
    compile_conversation_validator,
    load_compiled_conversation_schema,
    load_schema,
    validate_conversation,
    validate_schema_compatibility,
)
from memory.observability.metrics import metrics
from memory.observability.tracing import start_observability_span
from memory.provider_models import VectorProviderAlias, VectorProviderName

logger = logging.getLogger(__name__)


class EmbeddingProvider(Protocol):
    dimension: int

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class LocalEmbeddingProvider:
    """Deterministic local embedding provider for offline/local-first mode."""

    def __init__(self, dimensions: int = 32):
        self.dimension = dimensions

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [_hash_to_vector(text, self.dimension) for text in texts]


class HttpEmbeddingProvider:
    """HTTP embeddings endpoint client using the OpenAI-compatible schema."""

    def __init__(
        self,
        embedding_model: str = "text-embedding-3-small",
        dimension: int = 1536,
        base_url: str = "http://localhost:11434/v1",
        api_key: str | None = None,
        max_batch_size: int = 128,
        max_batch_input_bytes: int = 1_000_000,
    ):
        key = api_key or os.getenv("EMBEDDING_ENDPOINT_API_KEY")
        if not key:
            logger.warning("EMBEDDING_ENDPOINT_API_KEY is required when providers.embeddings=http")

        self.base_url = base_url.rstrip("/")
        self.api_key = key or ""
        self.embedding_model = embedding_model
        self.dimension = dimension
        self.max_batch_size = max_batch_size
        self.max_batch_input_bytes = max_batch_input_bytes

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        payload = {
            "model": self.embedding_model,
            "input": texts,
        }
        request = urllib.request.Request(
            f"{self.base_url}/embeddings",
            data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                response_body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Embedding endpoint returned HTTP {exc.code}: {redact_secrets(detail)}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Embedding endpoint request failed: {redact_secrets(str(exc.reason))}"
            ) from exc
        try:
            parsed = json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Embedding endpoint returned invalid JSON") from exc
        data = parsed.get("data") if isinstance(parsed, dict) else None
        if not isinstance(data, list):
            raise RuntimeError("Embedding endpoint response must include a data array")
        embeddings_by_index: dict[int, list[float]] = {}
        unindexed_embeddings: list[list[float]] = []
        saw_index = False
        saw_unindexed = False
        for item in data:
            if not isinstance(item, dict) or not isinstance(item.get("embedding"), list):
                raise RuntimeError("Embedding endpoint response item is missing embedding")
            vector = item["embedding"]
            if len(vector) != self.dimension:
                raise RuntimeError(
                    "Embedding endpoint returned vector dimensionality "
                    f"{len(vector)}; expected {self.dimension}"
                )
            parsed_vector = _parse_embedding_vector(vector)
            response_index = item.get("index")
            if response_index is None:
                saw_unindexed = True
                unindexed_embeddings.append(parsed_vector)
                continue
            saw_index = True
            if (
                isinstance(response_index, bool)
                or not isinstance(response_index, int)
                or response_index < 0
                or response_index >= len(texts)
                or response_index in embeddings_by_index
            ):
                raise RuntimeError("Embedding endpoint response contains an invalid index")
            embeddings_by_index[response_index] = parsed_vector
        if saw_index and saw_unindexed:
            raise RuntimeError("Embedding endpoint response mixes indexed and unindexed items")
        embeddings = (
            [embeddings_by_index[index] for index in range(len(texts))]
            if saw_index and len(embeddings_by_index) == len(texts)
            else unindexed_embeddings
        )
        if len(embeddings) != len(texts):
            raise RuntimeError(
                f"Embedding endpoint returned {len(embeddings)} vectors for {len(texts)} inputs"
            )
        return embeddings


def _parse_embedding_vector(vector: list[Any]) -> list[float]:
    parsed: list[float] = []
    for value in vector:
        if isinstance(value, bool):
            raise RuntimeError("Embedding endpoint returned an invalid vector component")
        try:
            component = float(value)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                "Embedding endpoint returned an invalid vector component"
            ) from exc
        if not math.isfinite(component):
            raise RuntimeError("Embedding endpoint returned an invalid vector component")
        parsed.append(component)
    return parsed


@dataclass
class RuntimeDependencies:
    embedding_provider: EmbeddingProvider
    metadata_store: Any
    vector_store: Any
    health_state: dict[str, Any]
    schema_path: Path = SCHEMA_PATH
    conversation_schema: dict[str, Any] | None = None
    conversation_validator: Any | None = None
    allow_trusted_appends: bool = False
    tokenizer_enabled: bool = False
    tokenizer_encoding: str = "cl100k_base"
    ask_max_context_tokens: int = 2000
    chunking_strategy: str = "message"
    chunking_max_tokens: int = 800
    chunking_overlap_tokens: int = 80
    retrieval_vector_score_threshold: float = 7.5
    retrieval_keyword_enabled: bool = True
    retrieval_keyword_candidate_limit: int = 50
    retrieval_keyword_weight: float = 0.25
    retrieval_metadata_weight: float = 0.15
    retrieval_candidate_multiplier: int = 3
    retrieval_rank_fusion_k: int = 60
    retrieval_dense_candidate_weight: float = 1.0
    retrieval_lexical_candidate_weight: float = 1.0
    retrieval_fact_candidate_weight: float = 0.75
    retrieval_fact_candidate_limit: int = 25
    semantic_reranker: SemanticReranker | None = None
    reranker_candidate_limit: int = 25
    reranker_timeout_seconds: float = 0.5
    reranker_projection_text_limit: int = 2000
    query_planner: Any | None = None
    query_planner_timeout_seconds: float = 0.5
    fact_extractor: Any | None = None
    graph_enabled: bool = False
    retrieval_graph_enabled: bool = False
    retrieval_graph_quality_gate_passed: bool = False
    retrieval_graph_weight: float = 0.2
    retrieval_advanced_scoring_enabled: bool = False
    retrieval_recency_weight: float = 0.05
    retrieval_importance_weight: float = 0.15
    retrieval_pin_weight: float = 0.3
    retrieval_access_weight: float = 0.05


@dataclass(frozen=True)
class AuditContext:
    source_surface: str = "service"
    request_id: str | None = None


_VECTOR_COMPATIBILITY_METADATA_PREFIX = "vector_index_compatibility:"
_FALLBACK_POLICY_WARNED: set[str] = set()
_PRODUCTION_FALLBACK_POLICY_WARNED: set[str] = set()
_MEMORY_STATUS_ACTIVE = "active"
_MEMORY_STATUS_PENDING_REVIEW = "pending_review"
_MEMORY_STATUS_QUARANTINED = "quarantined"
_MEMORY_STATUS_REJECTED = "rejected"
_MEMORY_STATUS_ALL = "all"
_MEMORY_STATUS_VALUES = {
    _MEMORY_STATUS_ACTIVE,
    _MEMORY_STATUS_PENDING_REVIEW,
    _MEMORY_STATUS_QUARANTINED,
    _MEMORY_STATUS_REJECTED,
    _MEMORY_STATUS_ALL,
}
_REVIEWABLE_MEMORY_STATUSES = {
    _MEMORY_STATUS_PENDING_REVIEW,
    _MEMORY_STATUS_QUARANTINED,
}


@dataclass(frozen=True)
class ConversationFilters:
    source: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    tags: tuple[str, ...] = ()
    thread_id: str | None = None
    handoff_only: bool = False
    source_client: str | None = None
    source_session_id: str | None = None

    @classmethod
    def from_options(
        cls,
        *,
        source: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        tags: Sequence[str] | None = None,
        thread_id: str | None = None,
        handoff_only: bool = False,
        source_client: str | None = None,
        source_session_id: str | None = None,
    ) -> "ConversationFilters":
        return cls(
            source=str(source) if source else None,
            date_from=str(date_from) if date_from else None,
            date_to=str(date_to) if date_to else None,
            tags=tuple(str(tag) for tag in tags or () if str(tag)),
            thread_id=str(thread_id) if thread_id else None,
            handoff_only=bool(handoff_only),
            source_client=str(source_client) if source_client else None,
            source_session_id=str(source_session_id) if source_session_id else None,
        )

    @property
    def has_filters(self) -> bool:
        return bool(
            self.source
            or self.date_from
            or self.date_to
            or self.tags
            or self.thread_id
            or self.handoff_only
            or self.source_client
            or self.source_session_id
        )


@dataclass(frozen=True)
class FactFilters:
    query: str | None = None
    source: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    confidence: str | None = None
    status: str = "active"
    source_quality: str | None = None
    save_intent: str | None = None
    save_intent_source: str | None = None
    freshness_from: str | None = None
    freshness_to: str | None = None

    @classmethod
    def from_options(
        cls,
        *,
        query: str | None = None,
        source: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        confidence: str | None = None,
        status: str | None = None,
        source_quality: str | None = None,
        save_intent: str | None = None,
        save_intent_source: str | None = None,
        freshness_from: str | None = None,
        freshness_to: str | None = None,
    ) -> "FactFilters":
        normalized_status = str(status or "active").lower()
        if normalized_status not in {"active", "superseded", "all"}:
            raise ValueError("status must be one of: active, superseded, all")
        return cls(
            query=str(query).strip() if query and str(query).strip() else None,
            source=str(source) if source else None,
            date_from=str(date_from) if date_from else None,
            date_to=str(date_to) if date_to else None,
            confidence=str(confidence) if confidence else None,
            status=normalized_status,
            source_quality=str(source_quality) if source_quality else None,
            save_intent=str(save_intent) if save_intent else None,
            save_intent_source=str(save_intent_source) if save_intent_source else None,
            freshness_from=str(freshness_from) if freshness_from else None,
            freshness_to=str(freshness_to) if freshness_to else None,
        )

    @property
    def include_superseded(self) -> bool:
        return self.status in {"superseded", "all"}


class _AskResponseKey(StrEnum):
    STATUS = "status"
    RESULTS = "results"
    ANSWER = "answer"
    CITATIONS = "citations"
    CONFIDENCE = "confidence"
    CONFIDENCE_REASON = "confidence_reason"
    ANSWER_BASIS = "answer_basis"
    PROVENANCE = "provenance"
    EVIDENCE = "evidence"
    STRUCTURED_EVIDENCE = "structured_evidence"
    FACTS = "facts"
    LATEST = "latest"
    FACT_TIMELINE = "fact_timeline"
    CONTEXT_TOKENS_USED = "context_tokens_used"
    CHUNKS_SELECTED = "chunks_selected"
    CHUNKS_DROPPED = "chunks_dropped"
    CONTEXT_TRUNCATED = "context_truncated"
    TOKENIZER_USED = "tokenizer_used"
    HANDOFF = "handoff"
    INTERPRETED_SCOPE = "interpreted_scope"


class _AskResponseStatus(StrEnum):
    OK = "ok"


class _AskAnswerBasis(StrEnum):
    DIRECT_MEMORY = "direct_memory"
    FACT_LAYER = "fact_layer"
    MIXED = "mixed"
    CONFLICT = "conflict"
    NOT_FOUND = "not_found"


class _FactQueryKey(StrEnum):
    TEXT = "query"


class _FactQualifierKey(StrEnum):
    CORRECTS = "corrects"
    ITEM = "item"
    NORMALIZATION = "normalization"
    PREFERENCE = "preference"
    SAVE_INTENT = "save_intent"
    SAVE_INTENT_EVIDENCE = "save_intent_evidence"
    SAVE_INTENT_SOURCE = "save_intent_source"
    SOURCE_ROLE = "source_role"
    EXTRACTION = "extraction"
    TOPIC = "topic"


class _FactSourceRole(StrEnum):
    ASSISTANT = "assistant"
    USER = "user"


class _FactEvidenceType(StrEnum):
    FACT = "fact"


class _EvidenceCandidateType(StrEnum):
    FACT = "fact"
    CHUNK = "chunk"


@dataclass(frozen=True)
class _EvidenceCandidate:
    kind: _EvidenceCandidateType
    payload: dict[str, Any]
    relevance: float
    source_quality: float
    confidence: float
    freshness_at: str
    correction_status: bool
    direct_support: bool

    @property
    def rank_key(self) -> tuple[float, float, float, float, str, float]:
        return (
            float(self.direct_support),
            float(self.correction_status),
            self.source_quality,
            self.confidence,
            self.freshness_at,
            self.relevance,
        )


class _FactSubject(StrEnum):
    USER = "user"


class _FactPredicate(StrEnum):
    COMMAND_NAME = "command_name"
    CREATOR = "creator"
    DESCRIPTION = "description"
    INDEXING_STRATEGY = "indexing_strategy"
    LIKES = "likes"
    OWNS_ITEM = "owns_item"
    PROFILE_IDENTITY = "profile_identity"
    PROFILE_LOCATION = "profile_location"
    PROFILE_NAME = "profile_name"
    PROFILE_ROLE = "profile_role"
    RECURRING_TOPIC = "recurring_topic"


class _FactPredicatePrefix(StrEnum):
    FAVORITE = "favorite_"


class _FactItemPrefix(StrEnum):
    FAVORITE = "favorite "
    PREFERRED = "preferred "


class _StructuredEvidenceKey(StrEnum):
    FACTS = "facts"
    RESULTS = "results"


class _FactCorrectionGroup(StrEnum):
    ITEM = "item"
    NEW_VALUE = "new"
    OLD_VALUE = "old"


class _FactRuleName(StrEnum):
    OWN = "own"
    FAVORITE = "favorite"
    LIKES = "likes"
    CREATOR = "creator"
    SUBJECT_CREATOR = "subject_creator"
    COMMAND_NAME = "command_name"
    INDEXING_STRATEGY = "indexing_strategy"
    PROJECT_ATTRIBUTE = "project_attribute"
    PROJECT_ATTRIBUTE_CHANGE = "project_attribute_change"
    PROFILE_NAME = "profile_name"
    PROFILE_IDENTITY = "profile_identity"
    PROFILE_ROLE = "profile_role"
    PROFILE_LOCATION = "profile_location"


@dataclass(frozen=True)
class _FactCorrectionMatch:
    span: tuple[int, int]
    item: str
    new_value: str
    old_value: str


@dataclass(frozen=True)
class _ProfileSummaryLine:
    predicate: str
    value: str


@dataclass(frozen=True)
class _AppendDelta:
    relation: "_SnapshotRelation"
    messages: list[dict[str, Any]]
    incoming_covers_updated_history: bool


class _SnapshotRelation(StrEnum):
    EQUAL = "equal"
    APPEND = "append"
    STALE = "stale"


_PayloadKey = TypeVar("_PayloadKey", bound=StrEnum)


_RUNTIME: RuntimeDependencies | None = None
_MAX_EMBEDDING_RECOVERY_DEPTH = 8
_RUNTIME_OVERRIDE: ContextVar[RuntimeDependencies | None] = ContextVar(
    "amh_mvp_runtime_override", default=None
)
_SEARCH_OVERRIDE: ContextVar[Callable[..., dict[str, Any]] | None] = ContextVar(
    "amh_mvp_search_override", default=None
)
_AUDIT_CONTEXT: ContextVar[AuditContext] = ContextVar("amh_audit_context", default=AuditContext())


def set_audit_context(
    *, source_surface: str = "service", request_id: str | None = None
) -> Token[AuditContext]:
    return _AUDIT_CONTEXT.set(AuditContext(source_surface=source_surface, request_id=request_id))


def reset_audit_context(token: Token[AuditContext]) -> None:
    _AUDIT_CONTEXT.reset(token)


_SEARCH_CANDIDATE_MULTIPLIER = 3
_MAX_FILTER_FALLBACK_CANDIDATES = 1_000
_CONVERSATION_GROUP_SCORE_WINDOW = 0.25
_MAX_MESSAGES = 10_000
_MAX_MESSAGE_BYTES = 1_000_000
_MAX_PAYLOAD_BYTES = 25_000_000
_MAX_RAW_TRANSCRIPT_BYTES = 5_000_000
_MAX_METADATA_BYTES = 1_000_000
_MAX_METADATA_SUMMARY_CHARS = 2_000
_FACT_SOURCE_HYDRATION_BATCH_SIZE = 500
_MAX_AUTO_TAGS = 24
_MAX_SENSITIVE_FINDINGS = 16
_MAX_LINEAGE_DEPTH = 16
_MAX_LINEAGE_VALIDATION_DEPTH = 1024
_MAX_APPEND_ATTEMPTS = 3
_SENSITIVE_SCAN_EXCLUDED_KEYS = {
    "id",
    "conversation_id",
    "chunk_id",
    "conversation_hash",
    "created_at",
    "embedding_index",
    "hash",
    "imported_at",
    "imported_session_identity",
    "index_chunks",
    "message_hashes",
    "message_index",
    "owner_id",
    "parent_conversation_id",
    "project_id",
    "related_conversation_ids",
    "timestamp",
    "updated_at",
    "upstream_thread_id",
}
_ROLE_ALIASES = {
    "human": "user",
    "user_message": "user",
    "ai": "assistant",
    "bot": "assistant",
    "assistant_message": "assistant",
}
_TRANSCRIPT_LINE_RE = re.compile(r"^(User|Assistant):\s?(.*)$", re.IGNORECASE)
_SENSITIVE_CONTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "secret.private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE),
    ),
    (
        "secret.openai_api_key",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b"),
    ),
    (
        "secret.github_token",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    ),
    (
        "secret.slack_token",
        re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}\b"),
    ),
    (
        "secret.aws_access_key_id",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    (
        "secret.aws_secret_access_key",
        re.compile(
            r"\baws_secret_access_key\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{40}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "secret.bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b", re.IGNORECASE),
    ),
    (
        "secret.credential_url",
        re.compile(
            r"\b[A-Za-z][A-Za-z0-9+.-]{2,}://[^/\s:@]+:[^@\s/]{8,}@[^ \t\r\n]+",
            re.IGNORECASE,
        ),
    ),
    (
        "secret.named_credential",
        re.compile(
            r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret|token)"
            r"\s*[:=]\s*['\"]?[A-Za-z0-9][A-Za-z0-9._~+/=-]{15,}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "pii.ssn",
        re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"),
    ),
    (
        "pii.passport_number",
        re.compile(
            r"\bpassport(?:[_ -]?(?:number|no)|\s*#)?\s*[:=]\s*[A-Z0-9]{6,9}\b",
            re.IGNORECASE,
        ),
    ),
]
_PAYMENT_CARD_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:\d[ -]?){13,19}(?![A-Za-z0-9_-])")
_TOPIC_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("python", re.compile(r"\bpython\b", re.IGNORECASE)),
    (
        "javascript",
        re.compile(r"\b(javascript|js|node\.?js|typescript|ts)\b", re.IGNORECASE),
    ),
    ("sql", re.compile(r"\b(sql|sqlite|postgres|mysql|database|db)\b", re.IGNORECASE)),
    ("api", re.compile(r"\b(api|rest|endpoint|http|json-rpc)\b", re.IGNORECASE)),
    ("mcp", re.compile(r"\b(mcp|model context protocol)\b", re.IGNORECASE)),
    ("docker", re.compile(r"\b(docker|container|kubernetes|k8s)\b", re.IGNORECASE)),
    (
        "testing",
        re.compile(r"\b(test|tests|pytest|unit test|integration test)\b", re.IGNORECASE),
    ),
    (
        "machine-learning",
        re.compile(r"\b(ai|llm|rag|embedding|vector)\b", re.IGNORECASE),
    ),
    (
        "frontend",
        re.compile(r"\b(frontend|ui|css|html|react|vue|angular)\b", re.IGNORECASE),
    ),
    ("backend", re.compile(r"\b(backend|fastapi|flask|server)\b", re.IGNORECASE)),
]
_RESULT_MODES = result_mode_values()


@contextmanager
def _ingestion_stage(stage: str, **attributes: Any) -> Iterator[None]:
    started = time.perf_counter()
    with start_observability_span(
        f"ingestion.{stage}",
        attributes={
            "ingestion.stage": stage,
            **attributes,
        },
    ) as span:
        try:
            yield
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            if span is not None:
                span.set_attribute("memory.duration_ms", elapsed_ms)
            metrics.observe(
                "memory_ingestion_stage_duration_ms",
                elapsed_ms,
                stage=stage,
            )


_FACT_CORRECTION_ITEM = rf"(?P<{_FactCorrectionGroup.ITEM.value}>[A-Za-z0-9][A-Za-z0-9 _-]{{1,80}})"
_FACT_CORRECTION_NEW = rf"(?P<{_FactCorrectionGroup.NEW_VALUE.value}>[^.?!\n,]+?)"
_FACT_CORRECTION_OLD = rf"(?P<{_FactCorrectionGroup.OLD_VALUE.value}>[^.?!\n]+)"
_FACT_CORRECTION_RE = re.compile(
    rf"\b(?:(?:actually|no),?\s+|correction:\s+)?my\s+{_FACT_CORRECTION_ITEM}"
    rf"\s+is\s+{_FACT_CORRECTION_NEW},\s+not\s+{_FACT_CORRECTION_OLD}",
    re.IGNORECASE,
)
_FACT_REPLACES_CORRECTION_RE = re.compile(
    rf"\bcorrection:\s+{_FACT_CORRECTION_NEW}\s+replaces\s+{_FACT_CORRECTION_OLD}"
    rf"\s+for\s+my\s+{_FACT_CORRECTION_ITEM}",
    re.IGNORECASE,
)
_GENERIC_ATTRIBUTE_QUESTION_RE = re.compile(
    rf"\bwhat\s+is\s+(?:the\s+)?(?P<{FactField.SUBJECT.value}>[A-Za-z0-9][A-Za-z0-9 _-]{{1,120}})\??\s*$",
    re.IGNORECASE,
)
_GENERIC_ATTRIBUTE_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)
_FACT_RULES: list[tuple[_FactRuleName, re.Pattern[str]]] = [
    (
        _FactRuleName.OWN,
        re.compile(r"\bI\s+(?:have|own)\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.FAVORITE,
        re.compile(
            r"\bMy\s+(?:favorite|preferred)\s+"
            r"(?P<name>[A-Za-z0-9 _-]+?)\s+is\s+(?P<object>[^.?!\n]+)",
            re.IGNORECASE,
        ),
    ),
    (
        _FactRuleName.LIKES,
        re.compile(
            r"\bI\s+(?:really\s+)?(?:like|enjoy|prefer)\s+(?P<object>[^.?!\n]+)",
            re.IGNORECASE,
        ),
    ),
    (
        _FactRuleName.CREATOR,
        re.compile(r"\bThe\s+creator\s+is\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.SUBJECT_CREATOR,
        re.compile(
            r"\b(?P<subject>[A-Z][A-Za-z0-9 _-]{1,80})\s+creator\s+is\s+(?P<object>[^.?!\n]+)",
            re.IGNORECASE,
        ),
    ),
    (
        _FactRuleName.COMMAND_NAME,
        re.compile(r"\bThe\s+command\s+name\s+is\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.INDEXING_STRATEGY,
        re.compile(r"\bThe\s+indexing\s+strategy\s+is\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.PROJECT_ATTRIBUTE,
        re.compile(
            rf"\b(?P<{FactField.SUBJECT.value}>[A-Z][A-Za-z0-9 _-]{{1,80}})\s+is\s+"
            rf"(?P<{FactField.OBJECT.value}>[^.?!\n]+)",
            re.IGNORECASE,
        ),
    ),
    (
        _FactRuleName.PROJECT_ATTRIBUTE_CHANGE,
        re.compile(
            rf"\b(?P<{FactField.SUBJECT.value}>[A-Z][A-Za-z0-9 _-]{{1,80}})\s+"
            rf"(?:changes|changed)\s+to\s+(?P<{FactField.OBJECT.value}>[^.?!\n]+?)"
            r"(?:\s+on\s+\d{4}-\d{2}-\d{2})?(?=$|[.?!\n])",
            re.IGNORECASE,
        ),
    ),
    (
        _FactRuleName.PROFILE_NAME,
        re.compile(r"\bMy\s+name\s+is\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.PROFILE_IDENTITY,
        re.compile(r"\bI\s+am\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.PROFILE_IDENTITY,
        re.compile(r"\bI'm\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.PROFILE_ROLE,
        re.compile(r"\bI\s+work\s+as\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
    (
        _FactRuleName.PROFILE_LOCATION,
        re.compile(r"\bI\s+live\s+in\s+(?P<object>[^.?!\n]+)", re.IGNORECASE),
    ),
]
_FACT_INLINE_CORRECTION_RE = re.compile(r",\s+not\s+[^.?!\n]+", re.IGNORECASE)
_NOISY_PROJECT_ATTRIBUTE_SUBJECT_TOKENS = {
    "favorite",
    "favourite",
    "preferred",
    "question",
    "remember",
    "remeber",
}
_FACT_QUESTION_STOPWORDS = {
    "about",
    "answer",
    "did",
    "discuss",
    "do",
    "does",
    "favorite",
    "favourite",
    "for",
    "from",
    "handle",
    "have",
    "how",
    "is",
    "like",
    "likes",
    "me",
    "memory",
    "my",
    "own",
    "prefer",
    "preference",
    "please",
    "source",
    "the",
    "this",
    "typo",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
}
_GENERIC_FACT_PROJECTION_QUESTION_PREFIXES = (
    "are ",
    "can ",
    "could ",
    "did ",
    "do ",
    "does ",
    "is ",
    "should ",
    "what ",
    "which ",
    "who ",
    "would ",
)
_PROFILE_SUMMARY_FACT_LIMIT = 12
_PROFILE_SUMMARY_EMPTY_TEXT = "No active profile facts match the requested filters."
_PROFILE_SUMMARY_FALLBACK_PREDICATE = "fact"
_COMMON_FACT_SPELLING_CORRECTIONS = {
    "aniversary": "anniversary",
    "anniversery": "anniversary",
}
_MONTH_NAMES = {
    "january": "January",
    "february": "February",
    "march": "March",
    "april": "April",
    "may": "May",
    "june": "June",
    "july": "July",
    "august": "August",
    "september": "September",
    "october": "October",
    "november": "November",
    "december": "December",
}
_NAME_LIKE_PREDICATES = {
    _FactPredicate.CREATOR.value,
    _FactPredicate.PROFILE_NAME.value,
}


def _redacted_startup_error(component: str, exc: Exception) -> RuntimeError:
    message = redact_secrets(f"{component} initialization failed: {type(exc).__name__}: {exc}")
    return RuntimeError(message)


def build_runtime(
    config: HubConfig | dict[str, Any] | None = None,
) -> RuntimeDependencies:
    cfg = parse_config(config) if isinstance(config, dict) else (config or load_config())
    ensure_token_hash_secret(cfg)
    schema_path = Path(cfg.schema_config.file) if cfg.schema_config.file else SCHEMA_PATH
    conversation_schema, conversation_validator = load_compiled_conversation_schema(schema_path)
    validate_schema_compatibility(conversation_schema)
    data_dir = Path(cfg.paths.data_dir)
    try:
        if cfg.providers.metadata_db == "postgres":
            metadata_store = PostgresMetadataStore(cfg.storage.metadata_providers.postgres.url)
        elif cfg.providers.metadata_db == "mongodb":
            mongodb_config = cfg.storage.metadata_providers.mongodb
            metadata_store = MongoDBMetadataStore(
                uri=mongodb_config.uri,
                database=mongodb_config.database,
                conversations_collection=mongodb_config.conversations_collection,
                facts_collection=mongodb_config.facts_collection,
                generated_summaries_collection=mongodb_config.generated_summaries_collection,
                schema_collection=mongodb_config.schema_collection,
            )
        else:
            metadata_store = SQLiteMetadataStore(data_dir / "metadata.sqlite3")
    except Exception as exc:
        raise _redacted_startup_error("Metadata provider", exc) from exc
    _validate_metadata_schema(
        metadata_store=metadata_store,
        supported_versions=cfg.storage.metadata_schema_versions,
    )

    if cfg.providers.embeddings == "http":
        embedding_provider: EmbeddingProvider = HttpEmbeddingProvider(
            cfg.providers.embedding_model,
            cfg.providers.embedding_dimension,
            cfg.embedding_endpoint.base_url,
            cfg.embedding_endpoint.api_key,
            cfg.embedding_endpoint.max_batch_size,
            cfg.embedding_endpoint.max_batch_input_bytes,
        )
    else:
        embedding_provider = LocalEmbeddingProvider()

    expected_dimension = embedding_provider.dimension
    requested_vector_provider = (
        VectorProviderName.MEMORY.value
        if cfg.providers.vector_db == VectorProviderAlias.IN_MEMORY.value
        else cfg.providers.vector_db
    )
    _log_startup_policy(cfg=cfg, requested_vector_provider=requested_vector_provider)
    vector_fallback_active = False
    fallback_reasons: list[str] = []
    if requested_vector_provider == VectorProviderName.MEMORY.value:
        vector_store = InMemoryVectorStore(dimension=expected_dimension)
    else:
        try:
            vector_store = _build_vector_store(
                provider=requested_vector_provider,
                cfg=cfg,
                data_dir=data_dir,
                expected_dimension=expected_dimension,
            )
        except Exception as exc:
            if not cfg.storage.vector.allow_fallback:
                raise _redacted_startup_error("Vector provider", exc) from exc
            logger.warning(
                "Vector store initialization failed (%s); falling back to in-memory provider",
                redact_secrets(f"{type(exc).__name__}: {exc}"),
                extra={
                    "event": "vector_fallback_activated",
                    "requested_vector_provider": requested_vector_provider,
                    "effective_vector_provider": VectorProviderName.MEMORY.value,
                    "error_type": type(exc).__name__,
                },
            )
            vector_store = InMemoryVectorStore(dimension=expected_dimension)
            vector_fallback_active = True
            fallback_reasons.append(type(exc).__name__)

    _validate_vector_dimension(embedding_dimension=expected_dimension, vector_store=vector_store)
    actual_vector_provider = (
        VectorProviderName.MEMORY.value if vector_fallback_active else requested_vector_provider
    )
    vector_health = vector_store.health() if hasattr(vector_store, "health") else {}
    embedding_index_metadata = _embedding_index_metadata(
        cfg=cfg,
        embedding_provider=embedding_provider,
        vector_provider=actual_vector_provider,
        vector_store=vector_store,
        vector_health=vector_health,
    )
    embedding_index_mismatch = _validate_embedding_index_metadata(
        metadata_store=metadata_store,
        vector_provider=actual_vector_provider,
        vector_store=vector_store,
        vector_health=vector_health,
        embedding_index_metadata=embedding_index_metadata,
    )

    if cfg.storage.dry_run:
        logger.warning("DRY-RUN enabled: write operations will be skipped")
        metadata_store = DryRunMetadataStore(metadata_store)
        vector_store = DryRunVectorStore(vector_store)

    mode = "ok"
    if vector_fallback_active:
        mode = "degraded"
    if cfg.storage.dry_run:
        mode = "dry_run"
    health_state = {
        "mode": mode,
        "metadata_provider": cfg.providers.metadata_db,
        "vector_provider": actual_vector_provider,
        "requested_vector_provider": requested_vector_provider,
        "vector_fallback_active": vector_fallback_active,
        "reasons": fallback_reasons,
        "embedding": embedding_index_metadata["embedding"],
        "embedding_health": _embedding_readiness(
            cfg=cfg,
            embedding_provider=embedding_provider,
            live_probe=cfg.observability.embedding_readiness_probe,
        ),
        "tokenizer_enabled": cfg.tokenizer.enabled,
        "vector_index": embedding_index_metadata["vector_index"],
        "embedding_index_mismatch": embedding_index_mismatch,
    }

    return RuntimeDependencies(
        embedding_provider=embedding_provider,
        metadata_store=metadata_store,
        vector_store=vector_store,
        health_state=health_state,
        schema_path=schema_path,
        conversation_schema=conversation_schema,
        conversation_validator=conversation_validator,
        allow_trusted_appends=cfg.storage.allow_trusted_appends,
        tokenizer_enabled=cfg.tokenizer.enabled,
        tokenizer_encoding=cfg.tokenizer.encoding,
        ask_max_context_tokens=cfg.ask.max_context_tokens,
        chunking_strategy=cfg.chunking.strategy,
        chunking_max_tokens=cfg.chunking.max_tokens,
        chunking_overlap_tokens=cfg.chunking.overlap_tokens,
        retrieval_vector_score_threshold=cfg.retrieval.vector_score_threshold,
        retrieval_keyword_enabled=cfg.retrieval.keyword_enabled,
        retrieval_keyword_candidate_limit=cfg.retrieval.keyword_candidate_limit,
        retrieval_keyword_weight=cfg.retrieval.keyword_weight,
        retrieval_metadata_weight=cfg.retrieval.metadata_weight,
        retrieval_candidate_multiplier=cfg.retrieval.candidate_multiplier,
        retrieval_rank_fusion_k=cfg.retrieval.rank_fusion_k,
        retrieval_dense_candidate_weight=cfg.retrieval.dense_candidate_weight,
        retrieval_lexical_candidate_weight=cfg.retrieval.lexical_candidate_weight,
        retrieval_fact_candidate_weight=cfg.retrieval.fact_candidate_weight,
        retrieval_fact_candidate_limit=cfg.retrieval.fact_candidate_limit,
        reranker_candidate_limit=cfg.retrieval.reranker_candidate_limit,
        reranker_timeout_seconds=cfg.retrieval.reranker_timeout_seconds,
        reranker_projection_text_limit=cfg.retrieval.reranker_projection_text_limit,
        graph_enabled=cfg.memory.graph_enabled,
        retrieval_graph_enabled=cfg.retrieval.graph_enabled,
        retrieval_graph_quality_gate_passed=cfg.retrieval.graph_quality_gate_passed,
        retrieval_graph_weight=cfg.retrieval.graph_weight,
        retrieval_advanced_scoring_enabled=cfg.retrieval.advanced_scoring_enabled,
        retrieval_recency_weight=cfg.retrieval.recency_weight,
        retrieval_importance_weight=cfg.retrieval.importance_weight,
        retrieval_pin_weight=cfg.retrieval.pin_weight,
        retrieval_access_weight=cfg.retrieval.access_weight,
    )


def _build_vector_store(
    *,
    provider: str,
    cfg: HubConfig,
    data_dir: Path,
    expected_dimension: int,
) -> Any:
    if provider == VectorProviderName.LANCEDB.value:
        return LanceDBVectorStore(data_dir / "lancedb", dimension=expected_dimension)
    if provider == VectorProviderName.CHROMADB.value:
        chroma_config = cfg.storage.vector_providers.chromadb
        return ChromaDBVectorStore(
            path=chroma_config.path,
            url=chroma_config.url,
            host=chroma_config.host,
            port=chroma_config.port,
            collection_name=chroma_config.collection,
            dimension=expected_dimension,
        )
    if provider == VectorProviderName.QDRANT.value:
        qdrant_config = cfg.storage.vector_providers.qdrant
        return QdrantVectorStore(
            url=qdrant_config.url,
            api_key=qdrant_config.api_key,
            collection_name=qdrant_config.collection,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
            prefer_grpc=qdrant_config.prefer_grpc,
        )
    if provider == VectorProviderName.MILVUS.value:
        milvus_config = cfg.storage.vector_providers.milvus
        return MilvusVectorStore(
            uri=milvus_config.uri,
            token=milvus_config.token,
            collection_name=milvus_config.collection,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    if provider == VectorProviderName.WEAVIATE.value:
        weaviate_config = cfg.storage.vector_providers.weaviate
        return WeaviateVectorStore(
            url=weaviate_config.url,
            api_key=weaviate_config.api_key,
            collection_name=weaviate_config.collection,
            dimension=expected_dimension,
        )
    if provider == VectorProviderName.MONGODB_ATLAS.value:
        atlas_config = cfg.storage.vector_providers.mongodb_atlas
        return MongoDBAtlasVectorStore(
            uri=atlas_config.uri,
            database=atlas_config.database,
            collection_name=atlas_config.collection,
            index_name=atlas_config.index,
            dimension=expected_dimension,
        )
    if provider == VectorProviderName.ELASTICSEARCH.value:
        elastic_config = cfg.storage.vector_providers.elasticsearch
        return ElasticsearchVectorStore(
            url=elastic_config.url,
            username=elastic_config.username,
            password=elastic_config.password,
            index_name=elastic_config.index,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    if provider == VectorProviderName.OPENSEARCH.value:
        opensearch_config = cfg.storage.vector_providers.opensearch
        return OpenSearchVectorStore(
            url=opensearch_config.url,
            username=opensearch_config.username,
            password=opensearch_config.password,
            index_name=opensearch_config.index,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    if provider == VectorProviderName.REDIS.value:
        redis_config = cfg.storage.vector_providers.redis
        return RedisVectorStore(
            url=redis_config.url,
            index_name=redis_config.index,
            key_prefix=redis_config.key_prefix,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    if provider == VectorProviderName.PINECONE.value:
        pinecone_config = cfg.storage.vector_providers.pinecone
        return PineconeVectorStore(
            api_key=pinecone_config.api_key,
            index_name=pinecone_config.index,
            namespace=pinecone_config.namespace,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
            cloud=pinecone_config.cloud,
            region=pinecone_config.region,
            create_index=pinecone_config.create_index,
        )
    if provider == VectorProviderName.TURBOPUFFER.value:
        turbopuffer_config = cfg.storage.vector_providers.turbopuffer
        return TurbopufferVectorStore(
            api_key=turbopuffer_config.api_key,
            namespace=turbopuffer_config.namespace,
            region=turbopuffer_config.region,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    if provider == VectorProviderName.VESPA.value:
        vespa_config = cfg.storage.vector_providers.vespa
        return VespaVectorStore(
            url=vespa_config.url,
            token=vespa_config.token,
            namespace=vespa_config.namespace,
            schema=vespa_config.schema_name,
            rank_profile=vespa_config.rank_profile,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    if provider == VectorProviderName.TYPESENSE.value:
        typesense_config = cfg.storage.vector_providers.typesense
        return TypesenseVectorStore(
            url=typesense_config.url,
            api_key=typesense_config.api_key,
            collection_name=typesense_config.collection,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    if provider == VectorProviderName.PGVECTOR.value:
        pgvector_config = cfg.storage.vector_providers.pgvector
        return PGVectorStore(
            pgvector_config.url,
            table_name=pgvector_config.table_name,
            dimension=expected_dimension,
            distance=cfg.storage.vector.distance,
        )
    raise ValueError(f"Unsupported vector provider: {provider}")


def configure_runtime(
    *,
    runtime: RuntimeDependencies | None = None,
    config: HubConfig | dict[str, Any] | None = None,
) -> RuntimeDependencies:
    global _RUNTIME
    _RUNTIME = runtime or build_runtime(config)
    return _RUNTIME


@contextmanager
def runtime_context(runtime: RuntimeDependencies) -> Iterator[None]:
    token = _RUNTIME_OVERRIDE.set(runtime)
    try:
        yield
    finally:
        _RUNTIME_OVERRIDE.reset(token)


@contextmanager
def search_context(search_operation: Callable[..., dict[str, Any]]) -> Iterator[None]:
    token = _SEARCH_OVERRIDE.set(search_operation)
    try:
        yield
    finally:
        _SEARCH_OVERRIDE.reset(token)


class MVPIngestionService:
    """Runtime-bound facade for the deterministic MVP ingestion operations."""

    def __init__(self, runtime: RuntimeDependencies):
        self._runtime = runtime

    def _call(self, operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        with runtime_context(self._runtime):
            return operation(*args, **kwargs)

    def ingest_messages(self, conversation_json: Any, **kwargs: Any) -> dict[str, Any]:
        return self._call(ingest_messages, conversation_json, **kwargs)

    def validate_messages(self, conversation_json: Any, **kwargs: Any) -> None:
        self._call(validate_messages, conversation_json, **kwargs)

    def store_pending_review_memory(
        self, conversation_json: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        return self._call(store_pending_review_memory, conversation_json, **kwargs)

    def search(self, *, query: str, **kwargs: Any) -> dict[str, Any]:
        return self._call(search, query=query, **kwargs)

    def retrieve(self, memory_id: str, **kwargs: Any) -> dict[str, Any] | None:
        return self._call(retrieve, memory_id, **kwargs)

    def ask(self, *, question: str, **kwargs: Any) -> dict[str, Any]:
        return self._call(ask, question=question, **kwargs)

    def runtime_health(self) -> dict[str, Any]:
        return self._call(runtime_health)

    def fact_search(self, **kwargs: Any) -> dict[str, Any]:
        return self._call(fact_search, **kwargs)

    def profile_get(self, subject: str = "user", **kwargs: Any) -> dict[str, Any]:
        return self._call(profile_get, subject, **kwargs)

    def fact_supersede(self, fact_id: str, superseded_by: str, **kwargs: Any) -> dict[str, Any]:
        return self._call(fact_supersede, fact_id, superseded_by, **kwargs)

    def approve_pending_memory(self, memory_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._call(approve_pending_memory, memory_id, **kwargs)

    def reject_pending_memory(self, memory_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._call(reject_pending_memory, memory_id, **kwargs)

    def project_list(self, **kwargs: Any) -> dict[str, Any]:
        return self._call(project_list, **kwargs)

    def project_default_get(self, **kwargs: Any) -> dict[str, Any]:
        return self._call(project_default_get, **kwargs)

    def project_get(self, project_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._call(project_get, project_id, **kwargs)

    def authenticate_bearer_token(self, token: str) -> str | None:
        return self._call(authenticate_bearer_token, token)

    def authenticate_bearer_token_context(self, token: str) -> dict[str, object] | None:
        return self._call(authenticate_bearer_token_context, token)

    def find_or_create_oauth_identity(self, **kwargs: Any) -> dict[str, object]:
        return self._call(find_or_create_oauth_identity, **kwargs)

    def create_web_session(self, **kwargs: Any) -> dict[str, object]:
        return self._call(create_web_session, **kwargs)

    def web_session_for_hash(self, session_id_hash: str) -> dict[str, object] | None:
        return self._call(web_session_for_hash, session_id_hash)

    def revoke_web_session(self, session_id_hash: str) -> bool:
        return self._call(revoke_web_session, session_id_hash)

    def create_auth_token(self, **kwargs: Any) -> dict[str, object]:
        return self._call(create_auth_token, **kwargs)

    def revoke_auth_token(self, token_id: str) -> dict[str, object] | None:
        return self._call(revoke_auth_token, token_id)

    def create_oauth_client(self, **kwargs: Any) -> dict[str, object]:
        return self._call(create_oauth_client, **kwargs)

    def oauth_client(self, client_id: str) -> dict[str, object] | None:
        return self._call(oauth_client, client_id)

    def create_oauth_authorization_code(self, **kwargs: Any) -> None:
        return self._call(create_oauth_authorization_code, **kwargs)

    def create_oauth_provider_state(self, **kwargs: Any) -> None:
        return self._call(create_oauth_provider_state, **kwargs)

    def consume_oauth_provider_state(self, **kwargs: Any) -> dict[str, object] | None:
        return self._call(consume_oauth_provider_state, **kwargs)

    def consume_oauth_authorization_code(
        self, code: str, **kwargs: Any
    ) -> dict[str, object] | None:
        return self._call(consume_oauth_authorization_code, code, **kwargs)

    def create_oauth_refresh_token(self, **kwargs: Any) -> dict[str, object]:
        return self._call(create_oauth_refresh_token, **kwargs)

    def oauth_refresh_token(self, refresh_token: str) -> dict[str, object] | None:
        return self._call(oauth_refresh_token, refresh_token)

    def consume_oauth_refresh_token(self, refresh_token: str) -> dict[str, object] | None:
        return self._call(consume_oauth_refresh_token, refresh_token)

    def revoke_oauth_refresh_token(self, refresh_token: str) -> bool:
        return self._call(revoke_oauth_refresh_token, refresh_token)

    def revoke_oauth_refresh_token_family(self, token_family_id: str) -> bool:
        return self._call(revoke_oauth_refresh_token_family, token_family_id)

    def revoke_oauth_authorization_for_access_token(self, access_token: str) -> bool:
        return self._call(revoke_oauth_authorization_for_access_token, access_token)


def _runtime() -> RuntimeDependencies:
    global _RUNTIME
    runtime_override = _RUNTIME_OVERRIDE.get()
    if runtime_override is not None:
        return runtime_override
    if _RUNTIME is None:
        _RUNTIME = build_runtime()
    return _RUNTIME


def validate_json(obj: dict[str, Any]) -> None:
    runtime = _runtime()
    schema = runtime.conversation_schema or load_schema(runtime.schema_path)
    validator = runtime.conversation_validator
    if validator is None:
        validator = compile_conversation_validator(schema)
        runtime.conversation_validator = validator
    validate_conversation(obj, validator=validator)


def infer_topics(messages: list[dict[str, Any]]) -> list[str]:
    text_blob = " ".join(str(message.get("text", "")) for message in messages)
    topics: list[str] = []
    for topic, pattern in _TOPIC_PATTERNS:
        if pattern.search(text_blob):
            topics.append(topic)
    return topics


def enrich_topics(obj: dict[str, Any]) -> None:
    metadata = obj.get("metadata")
    if not isinstance(metadata, dict):
        return

    existing = metadata.get("topics")
    inferred = infer_topics(obj.get("messages", []))
    if not inferred and not isinstance(existing, list):
        return

    merged: list[str] = []
    for topic in existing if isinstance(existing, list) else []:
        if isinstance(topic, str) and topic not in merged:
            merged.append(topic)
    for topic in inferred:
        if topic not in merged:
            merged.append(topic)

    metadata["topics"] = merged


def enrich_auto_tags(obj: dict[str, Any]) -> None:
    metadata = obj.get("metadata")
    if not isinstance(metadata, dict):
        return

    tag_sources: dict[str, list[str]] = {}
    for tag in _auto_tags_from_source(obj):
        _add_auto_tag(tag_sources, tag, "source")
    for tag in _auto_tags_from_topics(metadata):
        _add_auto_tag(tag_sources, tag, "topic")
    for tag in _auto_tags_from_entities(obj):
        _add_auto_tag(tag_sources, tag, "entity")
    for tag in _auto_tags_from_fact_predicates(obj):
        _add_auto_tag(tag_sources, tag, "fact_predicate")

    manual_tags = _manual_tag_set(metadata)
    auto_tags = [tag for tag in tag_sources if tag not in manual_tags][:_MAX_AUTO_TAGS]
    metadata["auto_tags"] = auto_tags
    metadata["tag_sources"] = {tag: tag_sources[tag] for tag in auto_tags}


def _add_auto_tag(tag_sources: dict[str, list[str]], tag: str, source: str) -> None:
    normalized = _normalize_auto_tag(tag)
    if not normalized:
        return
    sources = tag_sources.setdefault(normalized, [])
    if source not in sources:
        sources.append(source)


def _auto_tags_from_source(obj: dict[str, Any]) -> list[str]:
    source = str(obj.get("source", "")).strip()
    return [f"source:{source}"] if source else []


def _auto_tags_from_topics(metadata: dict[str, Any]) -> list[str]:
    topics = metadata.get("topics")
    if not isinstance(topics, list):
        return []
    return [str(topic) for topic in topics if isinstance(topic, str)]


def _auto_tags_from_entities(obj: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    title = obj.get("title")
    if isinstance(title, str):
        candidates.append(title)
    for message in obj.get("messages", []):
        if not isinstance(message, dict):
            continue
        text = message.get("text")
        if not isinstance(text, str):
            continue
        candidates.extend(
            match.group(0)
            for match in re.finditer(r"\b[A-Z][A-Za-z0-9]+(?:\s+[A-Z][A-Za-z0-9]+){1,4}\b", text)
        )
    return candidates


def _auto_tags_from_fact_predicates(obj: dict[str, Any]) -> list[str]:
    predicates = {
        str(fact.get("predicate", ""))
        for fact in extract_facts(obj)
        if isinstance(fact, dict) and fact.get("predicate")
    }
    return [f"fact:{predicate}" for predicate in sorted(predicates)]


def _manual_tag_set(metadata: dict[str, Any]) -> set[str]:
    tags = metadata.get("tags")
    if not isinstance(tags, list):
        return set()
    return {_normalize_auto_tag(str(tag)) for tag in tags if isinstance(tag, str)}


def _normalize_auto_tag(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9:_-]+", "-", value.strip().lower())
    normalized = re.sub(r"-{2,}", "-", normalized).strip("-_:")
    return normalized[:80]


def chunk_messages(obj: dict[str, Any]) -> list[dict[str, Any]]:
    return chunk_selected_messages(obj, obj.get("messages", []), start_index=0)


def chunk_selected_messages(
    obj: dict[str, Any], messages: list[dict[str, Any]], *, start_index: int
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    if not isinstance(messages, list):
        raise ValueError("Missing or invalid 'messages' key in conversation object")
    runtime = _runtime()
    conversation_id = str(obj["id"])
    for offset, message in enumerate(messages):
        message_hash = str(message["hash"])
        role = str(message["role"])
        text = str(message["text"])
        token_windows = _message_token_windows(
            text,
            max_tokens=runtime.chunking_max_tokens,
            overlap_tokens=runtime.chunking_overlap_tokens,
            encoding=runtime.tokenizer_encoding,
        )
        for token_window_index, chunk_text in enumerate(token_windows):
            chunk_index = start_index + len(chunks)
            chunks.append(
                {
                    IndexChunkField.CHUNK_ID.value: (
                        f"{conversation_id}:{chunk_index}:{message_hash}"
                    ),
                    IndexChunkField.CHUNK_INDEX.value: chunk_index,
                    "conversation_id": conversation_id,
                    IndexChunkField.MESSAGE_HASH.value: message_hash,
                    "message_index": start_index + offset,
                    IndexChunkField.TOKEN_WINDOW_INDEX.value: token_window_index,
                    IndexChunkField.ROLE.value: role,
                    IndexChunkField.TEXT.value: chunk_text,
                    IndexChunkField.INDEX_STATE.value: IndexState.PENDING.value,
                }
            )
    return chunks


def _message_token_windows(
    text: str,
    *,
    max_tokens: int,
    overlap_tokens: int,
    encoding: str,
) -> list[str]:
    if overlap_tokens >= max_tokens:
        raise ValueError("chunking.overlap_tokens must be less than chunking.max_tokens")
    return split_token_windows(
        text,
        max_tokens=max_tokens,
        overlap_tokens=overlap_tokens,
        encoding=encoding,
    )


def _attach_index_chunks(obj: dict[str, Any], chunks: list[dict[str, Any]]) -> None:
    metadata = obj.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        obj["metadata"] = metadata
    metadata[MetadataField.INDEX_CHUNKS.value] = [
        {
            IndexChunkField.CHUNK_ID.value: str(chunk[IndexChunkField.CHUNK_ID.value]),
            IndexChunkField.CHUNK_INDEX.value: int(chunk[IndexChunkField.CHUNK_INDEX.value]),
            IndexChunkField.MESSAGE_HASH.value: str(chunk[IndexChunkField.MESSAGE_HASH.value]),
            IndexChunkField.ROLE.value: str(chunk[IndexChunkField.ROLE.value]),
            IndexChunkField.TEXT.value: str(chunk[IndexChunkField.TEXT.value]),
            IndexChunkField.INDEX_STATE.value: str(
                chunk.get(IndexChunkField.INDEX_STATE.value, IndexState.PENDING.value)
            ),
        }
        for chunk in chunks
    ]


def embed_chunks(
    chunks: list[dict[str, Any]],
    *,
    project_id: str | None = None,
    owner_id: str | None = None,
    conversation: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    runtime = _runtime()
    text_batches = _embedding_text_batches(
        [str(chunk[IndexChunkField.TEXT.value]) for chunk in chunks],
        max_batch_size=getattr(runtime.embedding_provider, "max_batch_size", None),
        max_batch_input_bytes=getattr(
            runtime.embedding_provider, "max_batch_input_bytes", None
        ),
    )
    provider = str(runtime.health_state.get("embedding", {}).get("provider") or "unknown")
    model = str(runtime.health_state.get("embedding", {}).get("model") or "unknown")
    started = time.perf_counter()
    with _ingestion_stage(
        "embedding",
        provider=provider,
        model=model,
        chunk_count=len(chunks),
        batch_count=len(text_batches),
    ):
        try:
            recovered_chunks, vectors = _embed_chunks_with_recovery(chunks, text_batches)
            if recovered_chunks is not chunks:
                chunks[:] = recovered_chunks
                if conversation is not None:
                    _set_index_chunks_state(conversation, chunks, IndexState.PENDING)
                    _runtime().metadata_store.insert(conversation)
        except Exception as exc:
            metrics.increment(
                "memory_embedding_failures_total",
                provider=provider,
                error_type=type(exc).__name__,
            )
            raise
        finally:
            metrics.observe(
                "memory_embedding_duration_ms",
                (time.perf_counter() - started) * 1000,
                provider=provider,
                model=model,
            )
    if len(vectors) != len(chunks):
        raise ValueError("Embedding provider must return one vector per chunk")

    embeddings: list[dict[str, Any]] = []
    for chunk, vector in zip(chunks, vectors):
        embeddings.append(
            {
                IndexChunkField.CHUNK_ID.value: chunk.get(IndexChunkField.CHUNK_ID.value),
                IndexChunkField.CHUNK_INDEX.value: chunk[IndexChunkField.CHUNK_INDEX.value],
                "conversation_id": chunk.get("conversation_id"),
                "project_id": project_id,
                "owner_id": owner_id,
                IndexChunkField.MESSAGE_HASH.value: chunk.get(IndexChunkField.MESSAGE_HASH.value),
                IndexChunkField.INDEX_STATE.value: IndexState.INDEXED.value,
                IndexChunkField.ROLE.value: chunk[IndexChunkField.ROLE.value],
                IndexChunkField.TEXT.value: chunk[IndexChunkField.TEXT.value],
                "vector": [float(v) for v in vector],
            }
        )
    return embeddings


def _embed_chunks_with_recovery(
    chunks: list[dict[str, Any]], text_batches: list[list[str]],
) -> tuple[list[dict[str, Any]], list[list[float]]]:
    recovered_chunks: list[dict[str, Any]] = []
    vectors: list[list[float]] = []
    chunk_offset = 0
    for text_batch in text_batches:
        batch_chunks = chunks[chunk_offset : chunk_offset + len(text_batch)]
        batch_chunks, batch_vectors = _embed_batch_with_recovery(batch_chunks)
        recovered_chunks.extend(batch_chunks)
        vectors.extend(batch_vectors)
        chunk_offset += len(text_batch)
    if len(vectors) != len(recovered_chunks):
        raise ValueError("Embedding provider must return one vector per chunk")
    if len(recovered_chunks) == len(chunks):
        return chunks, vectors
    _renumber_recovered_chunks(recovered_chunks, chunks)
    return recovered_chunks, vectors


def _embed_batch_with_recovery(
    chunks: list[dict[str, Any]], *, depth: int = 0
) -> tuple[list[dict[str, Any]], list[list[float]]]:
    runtime = _runtime()
    texts = [str(chunk[IndexChunkField.TEXT.value]) for chunk in chunks]
    try:
        vectors = runtime.embedding_provider.embed_texts(texts)
        if len(vectors) != len(texts):
            raise ValueError("Embedding provider must return one vector per input")
        return chunks, vectors
    except Exception as exc:
        if not _is_embedding_input_length_error(exc):
            raise
        if depth >= _MAX_EMBEDDING_RECOVERY_DEPTH:
            raise RuntimeError(
                "Embedding input remained too long after bounded server-side recovery"
            ) from exc
        if len(chunks) > 1:
            recovered_chunks: list[dict[str, Any]] = []
            recovered_vectors: list[list[float]] = []
            for chunk in chunks:
                split_chunks, split_vectors = _embed_batch_with_recovery(
                    [chunk], depth=depth + 1
                )
                recovered_chunks.extend(split_chunks)
                recovered_vectors.extend(split_vectors)
            return recovered_chunks, recovered_vectors
        split_chunks = _split_chunk_for_embedding_recovery(chunks[0], depth=depth)
        if not split_chunks:
            raise RuntimeError(
                "Embedding input is too long to split for server-side recovery"
            ) from exc
        recovered_chunks: list[dict[str, Any]] = []
        recovered_vectors: list[list[float]] = []
        for split_chunk in split_chunks:
            nested_chunks, nested_vectors = _embed_batch_with_recovery(
                [split_chunk], depth=depth + 1
            )
            recovered_chunks.extend(nested_chunks)
            recovered_vectors.extend(nested_vectors)
        return recovered_chunks, recovered_vectors


def _is_embedding_input_length_error(exc: Exception) -> bool:
    message = str(exc).casefold()
    markers = (
        "input too long",
        "input too large",
        "context length",
        "maximum context",
        "max token",
        "token limit",
        "sequence length",
        "too many tokens",
    )
    return any(marker in message for marker in markers)


def _split_chunk_for_embedding_recovery(
    chunk: dict[str, Any], *, depth: int
) -> list[dict[str, Any]]:
    runtime = _runtime()
    text = str(chunk[IndexChunkField.TEXT.value])
    token_count = count_tokens(text, runtime.tokenizer_encoding)
    split_limit = max(1, (token_count + 1) // 2)
    overlap = min(runtime.chunking_overlap_tokens, split_limit - 1)
    windows = split_token_windows(
        text,
        max_tokens=split_limit,
        overlap_tokens=overlap,
        encoding=runtime.tokenizer_encoding,
    )
    if len(windows) <= 1:
        return []
    result: list[dict[str, Any]] = []
    base_chunk_id = str(chunk[IndexChunkField.CHUNK_ID.value])
    base_window_index = int(chunk.get(IndexChunkField.TOKEN_WINDOW_INDEX.value, 0))
    for window_index, window in enumerate(windows):
        recovered = dict(chunk)
        recovered[IndexChunkField.TEXT.value] = window
        recovered[IndexChunkField.TOKEN_WINDOW_INDEX.value] = base_window_index + window_index
        if window_index:
            recovered[IndexChunkField.CHUNK_ID.value] = (
                f"{base_chunk_id}:recovery-{depth}-{window_index}"
            )
        result.append(recovered)
    return result


def _renumber_recovered_chunks(
    recovered_chunks: list[dict[str, Any]], original_chunks: list[dict[str, Any]]
) -> None:
    if not recovered_chunks or not original_chunks:
        return
    start_index = int(original_chunks[0][IndexChunkField.CHUNK_INDEX.value])
    for offset, chunk in enumerate(recovered_chunks):
        chunk[IndexChunkField.CHUNK_INDEX.value] = start_index + offset


def _embedding_text_batches(
    texts: list[str],
    *,
    max_batch_size: object,
    max_batch_input_bytes: object,
) -> list[list[str]]:
    size_limit = (
        max_batch_size
        if isinstance(max_batch_size, int) and not isinstance(max_batch_size, bool)
        else len(texts) or 1
    )
    byte_limit = (
        max_batch_input_bytes
        if isinstance(max_batch_input_bytes, int)
        and not isinstance(max_batch_input_bytes, bool)
        else None
    )
    if size_limit < 1 or (byte_limit is not None and byte_limit < 1):
        raise ValueError("Embedding provider batch limits must be positive integers")

    batches: list[list[str]] = []
    current: list[str] = []
    current_bytes = 2  # JSON array brackets.
    for text in texts:
        text_bytes = len(json.dumps(text, ensure_ascii=False).encode("utf-8"))
        single_input_bytes = 2 + text_bytes
        if byte_limit is not None and single_input_bytes > byte_limit:
            raise ValueError("Embedding input exceeds provider max_batch_input_bytes")
        separator_bytes = 1 if current else 0
        if current and (
            len(current) >= size_limit
            or (
                byte_limit is not None
                and current_bytes + separator_bytes + text_bytes > byte_limit
            )
        ):
            batches.append(current)
            current = []
            current_bytes = 2
            separator_bytes = 0
        current.append(text)
        current_bytes += separator_bytes + text_bytes
    if current:
        batches.append(current)
    return batches


def _embedding_batch_input_bytes(texts: list[str]) -> int:
    return len(json.dumps(texts, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def store_metadata(obj: dict[str, Any]) -> str:
    runtime = _runtime()
    return runtime.metadata_store.insert(obj)


def store_vectors(
    metadata_id: str, embeddings: list[dict[str, Any]], replace: bool = False
) -> None:
    runtime = _runtime()
    provider = str(runtime.health_state.get("vector_provider") or "unknown")
    with _ingestion_stage(
        "vector_insert",
        vector_provider=provider,
        embedding_count=len(embeddings),
        replace=replace,
    ):
        runtime.vector_store.insert(metadata_id, embeddings, replace=replace)


def _lookup_by_conversation_hash(
    conversation_hash: str | None, *, project_id: str | None = None
) -> dict[str, Any] | None:
    if conversation_hash is None:
        return None
    store = _runtime().metadata_store
    if hasattr(store, "get_by_conversation_hash"):
        return store.get_by_conversation_hash(conversation_hash, project_id=project_id)
    for attr in ("by_id", "rows"):
        rows = getattr(store, attr, None)
        if isinstance(rows, dict):
            for conversation in rows.values():
                if _conversation_hash(
                    conversation
                ) == conversation_hash and _conversation_project_matches(conversation, project_id):
                    return conversation
    return None


def _lookup_same_thread(
    incoming: dict[str, Any], *, owner_id: str | None = None, project_id: str | None = None
) -> dict[str, Any] | None:
    store = _runtime().metadata_store
    metadata = incoming.get("metadata", {})
    imported_session_identity = (
        metadata.get(IMPORTED_SESSION_IDENTITY_KEY)
        if isinstance(metadata, dict)
        else None
    )
    if (
        isinstance(imported_session_identity, str)
        and imported_session_identity
        and project_id is not None
    ):
        if hasattr(store, "get_by_imported_session"):
            candidate = store.get_by_imported_session(
                imported_session_identity, project_id
            )
            if isinstance(candidate, dict) and _conversation_allowed(
                candidate, owner_id, project_id
            ):
                return candidate
            return None
        for attr in ("by_id", "rows"):
            rows = getattr(store, attr, None)
            if isinstance(rows, dict):
                for conversation in rows.values():
                    conversation_metadata = conversation.get("metadata", {})
                    if (
                        isinstance(conversation_metadata, dict)
                        and conversation_metadata.get(IMPORTED_SESSION_IDENTITY_KEY)
                        == imported_session_identity
                        and _conversation_allowed(
                            conversation, owner_id, project_id
                        )
                    ):
                        return conversation
    if not _runtime().allow_trusted_appends:
        return None

    memory_id = str(incoming.get("id", ""))
    if memory_id:
        existing = store.get(memory_id) if hasattr(store, "get") else None
        if isinstance(existing, dict):
            return existing if _conversation_allowed(existing, owner_id, project_id) else None

    upstream_thread_id = (
        metadata.get(ThreadMetadataKey.UPSTREAM_THREAD_ID) if isinstance(metadata, dict) else None
    )
    if isinstance(upstream_thread_id, str) and upstream_thread_id:
        source = str(incoming.get("source", ""))
        if hasattr(store, "get_by_upstream_thread"):
            candidate = store.get_by_upstream_thread(
                source, upstream_thread_id, project_id=project_id
            )
            if isinstance(candidate, dict) and _conversation_allowed(
                candidate, owner_id, project_id
            ):
                return candidate
            return None
        for attr in ("by_id", "rows"):
            rows = getattr(store, attr, None)
            if isinstance(rows, dict):
                for conversation in rows.values():
                    conversation_metadata = conversation.get("metadata", {})
                    if (
                        isinstance(conversation_metadata, dict)
                        and conversation.get("source") == source
                        and conversation_metadata.get(ThreadMetadataKey.UPSTREAM_THREAD_ID)
                        == upstream_thread_id
                    ):
                        if _conversation_allowed(conversation, owner_id, project_id):
                            return conversation
    return None


def _insert_new_conversation(obj: dict[str, Any]) -> tuple[str, bool]:
    store = _runtime().metadata_store
    provider = str(_runtime().health_state.get("metadata_provider") or "unknown")
    with _ingestion_stage("metadata_insert", metadata_provider=provider):
        if hasattr(store, "insert_new"):
            return store.insert_new(obj)
        duplicate = _lookup_by_conversation_hash(_conversation_hash(obj))
        if duplicate is not None:
            return str(duplicate["id"]), False
        if hasattr(store, "get"):
            existing = store.get(str(obj.get("id", "")))
            if isinstance(existing, dict):
                raise ValueError("unauthorized_update: conversation id already exists")
        return store.insert(obj), True


def _append_conversation(
    existing: dict[str, Any],
    incoming: dict[str, Any],
    new_messages: list[dict[str, Any]],
    *,
    incoming_covers_updated_history: bool = False,
) -> dict[str, Any]:
    updated = dict(existing)
    metadata = dict(updated.get("metadata", {}))
    incoming_metadata = incoming.get("metadata", {})
    messages = list(updated.get("messages", [])) + new_messages
    metadata["updated_at"] = incoming["metadata"]["updated_at"]
    incoming_message_hashes = (
        incoming_metadata.get("message_hashes")
        if isinstance(incoming_metadata, dict)
        else None
    )
    incoming_conversation_hash = (
        incoming_metadata.get("conversation_hash") if isinstance(incoming_metadata, dict) else None
    )
    can_reuse_incoming_identity = (
        incoming_covers_updated_history
        and isinstance(incoming_message_hashes, list)
        and len(incoming_message_hashes) == len(messages)
        and isinstance(incoming_conversation_hash, str)
    )
    if can_reuse_incoming_identity:
        assert isinstance(incoming_message_hashes, list)
        assert isinstance(incoming_conversation_hash, str)
        # Normalization has already recomputed and verified every message hash,
        # then derived this ordered aggregate identity from the complete incoming
        # history. Avoid rebuilding the same joined hash material during append.
        metadata["message_hashes"] = list(incoming_message_hashes)
        metadata["conversation_hash"] = incoming_conversation_hash
    else:
        metadata["message_hashes"] = [str(message["hash"]) for message in messages]
        metadata["conversation_hash"] = _project_scoped_conversation_hash(
            hash_ordered_messages(messages),
            project_id=(
                str(metadata["project_id"])
                if isinstance(metadata.get("project_id"), str)
                else None
            ),
        )
    if isinstance(incoming_metadata, dict):
        _merge_thread_metadata(metadata, incoming_metadata)
    updated["messages"] = messages
    updated["metadata"] = metadata
    return updated


def _persist_appended_conversation(
    existing: dict[str, Any],
    updated: dict[str, Any],
    new_messages: list[dict[str, Any]],
) -> None:
    store = _runtime().metadata_store
    provider = str(_runtime().health_state.get("metadata_provider") or "unknown")
    expected_conversation_hash = _conversation_hash(existing)
    with _ingestion_stage("metadata_insert", metadata_provider=provider, append=True):
        if hasattr(store, "append_messages"):
            store.append_messages(
                updated,
                new_messages,
                expected_conversation_hash=expected_conversation_hash,
            )
        else:
            current = store.get(str(updated["id"])) if hasattr(store, "get") else None
            if (
                not isinstance(current, dict)
                or _conversation_hash(current) != expected_conversation_hash
            ):
                raise ConcurrentAppendError("conversation changed during append")
            store.insert(updated)


def _conversation_hash(conversation: dict[str, Any]) -> str | None:
    metadata = conversation.get("metadata", {})
    if isinstance(metadata, dict):
        value = metadata.get("conversation_hash")
        if isinstance(value, str):
            return value
    return None


def _stamp_owner(conversation: dict[str, Any], *, owner_id: str | None) -> None:
    if owner_id is None:
        return
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        conversation["metadata"] = metadata
    metadata["owner_id"] = _validate_owner_id(owner_id)


def _stamp_project(conversation: dict[str, Any], *, project_id: str) -> None:
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        conversation["metadata"] = metadata
    metadata["project_id"] = _validate_project_id(project_id)


def _scope_conversation_hash(conversation: dict[str, Any], *, project_id: str | None) -> None:
    if project_id is None:
        return
    metadata = conversation.get("metadata", {})
    if not isinstance(metadata, dict):
        return
    conversation_hash = metadata.get("conversation_hash")
    if not isinstance(conversation_hash, str):
        return
    metadata["conversation_hash"] = _project_scoped_conversation_hash(
        conversation_hash, project_id=project_id
    )


def _project_scoped_conversation_hash(
    conversation_hash: str, *, project_id: str | None
) -> str:
    if project_id is None:
        return conversation_hash
    digest = hashlib.sha256(f"{project_id}\n{conversation_hash}".encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _normalize_thread_metadata(conversation: dict[str, Any]) -> None:
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        return
    thread_metadata = thread_metadata_from_mapping(metadata)
    if thread_metadata.thread_id is None and thread_metadata.upstream_thread_id:
        thread_metadata.thread_id = _derived_thread_id(
            str(conversation.get("source", "")), thread_metadata.upstream_thread_id
        )
    for key in ThreadMetadataKey:
        metadata.pop(key, None)
    metadata.update(thread_metadata.to_metadata_update())


def _normalize_handoff_provenance(conversation: dict[str, Any]) -> None:
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        return
    provenance = handoff_provenance_from_mapping(metadata)
    for key in HandoffProvenanceKey:
        metadata.pop(key, None)
    metadata.update(provenance.to_metadata_update())


def _merge_thread_metadata(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key in (
        ThreadMetadataKey.THREAD_ID,
        ThreadMetadataKey.UPSTREAM_THREAD_ID,
        ThreadMetadataKey.PARENT_CONVERSATION_ID,
    ):
        if key not in target and isinstance(incoming.get(key), str):
            target[key] = str(incoming[key])
    existing_related = target.get(ThreadMetadataKey.RELATED_CONVERSATION_IDS)
    incoming_related = incoming.get(ThreadMetadataKey.RELATED_CONVERSATION_IDS)
    related: list[str] = []
    if isinstance(existing_related, list):
        related.extend(str(item) for item in existing_related if isinstance(item, str))
    if isinstance(incoming_related, list):
        related.extend(str(item) for item in incoming_related if isinstance(item, str))
    if related:
        target[ThreadMetadataKey.RELATED_CONVERSATION_IDS] = _unique_strings(related)


def _derived_thread_id(source: str, upstream_thread_id: str) -> str:
    source_part = source.strip() or "unknown"
    return f"{source_part}:{upstream_thread_id}"


def _owner_id_from_conversation(conversation: Any) -> str | None:
    if not isinstance(conversation, dict):
        return None
    metadata = conversation.get("metadata", {})
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("owner_id")
    return str(value) if value is not None else None


def _conversation_owner_matches(conversation: Any, owner_id: str | None) -> bool:
    if owner_id is None:
        return True
    return _owner_id_from_conversation(conversation) == owner_id


def _project_id_from_conversation(conversation: Any) -> str | None:
    if not isinstance(conversation, dict):
        return None
    metadata = conversation.get("metadata", {})
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("project_id")
    return str(value) if value is not None else None


def _conversation_project_matches(conversation: Any, project_id: str | None) -> bool:
    if project_id is None:
        return True
    conversation_project_id = _project_id_from_conversation(conversation)
    if conversation_project_id is None and project_id == LOCAL_DEFAULT_PROJECT_ID:
        return True
    return conversation_project_id == project_id


def _memory_status(conversation: Any) -> str:
    if not isinstance(conversation, dict):
        return _MEMORY_STATUS_ACTIVE
    metadata = conversation.get("metadata", {})
    if not isinstance(metadata, dict):
        return _MEMORY_STATUS_ACTIVE
    value = metadata.get("memory_status")
    return str(value) if value is not None else _MEMORY_STATUS_ACTIVE


def _conversation_is_active(conversation: Any) -> bool:
    return _memory_status(conversation) == _MEMORY_STATUS_ACTIVE


def _validate_memory_status_filter(memory_status: str | None) -> str:
    normalized = str(memory_status or _MEMORY_STATUS_ACTIVE).lower()
    if normalized not in _MEMORY_STATUS_VALUES:
        raise ValueError(
            "memory_status must be one of: " + ", ".join(sorted(_MEMORY_STATUS_VALUES))
        )
    return normalized


def _conversation_authorized(
    conversation: Any, owner_id: str | None, project_id: str | None
) -> bool:
    if project_id is not None:
        return _conversation_project_matches(conversation, project_id)
    return _conversation_owner_matches(conversation, owner_id) and _conversation_project_matches(
        conversation, project_id
    )


def _conversation_allowed(conversation: Any, owner_id: str | None, project_id: str | None) -> bool:
    return _conversation_authorized(conversation, owner_id, project_id) and _conversation_is_active(
        conversation
    )


def _conversation_visible(
    conversation: Any, owner_id: str | None, project_id: str | None, memory_status: str | None
) -> bool:
    if not _conversation_authorized(conversation, owner_id, project_id):
        return False
    status_filter = _validate_memory_status_filter(memory_status)
    if status_filter == _MEMORY_STATUS_ALL:
        return True
    return _memory_status(conversation) == status_filter


def _lineage_parent_id(conversation: Any) -> str | None:
    if not isinstance(conversation, dict):
        return None
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(ThreadMetadataKey.PARENT_CONVERSATION_ID)
    return str(value) if value else None


def _lineage_view(
    conversation: dict[str, Any],
    *,
    owner_id: str | None,
    project_id: str,
) -> dict[str, Any]:
    ancestors: list[dict[str, str]] = []
    visited = {str(conversation.get("id", ""))}
    parent_id = _lineage_parent_id(conversation)
    missing_history = False
    cycle_detected = False
    store = _runtime().metadata_store

    while parent_id and len(ancestors) < _MAX_LINEAGE_DEPTH:
        if parent_id in visited:
            cycle_detected = True
            break
        visited.add(parent_id)
        parent = store.get(parent_id)
        if not _conversation_authorized(parent, owner_id, project_id):
            missing_history = True
            break
        ancestors.append({"id": parent_id})
        parent_id = _lineage_parent_id(parent)

    return {
        "ancestors": ancestors,
        "max_depth": _MAX_LINEAGE_DEPTH,
        "truncated": bool(parent_id) and len(ancestors) >= _MAX_LINEAGE_DEPTH,
        "missing_history": missing_history,
        "cycle_detected": cycle_detected,
    }


def _validate_lineage_parent(
    conversation: dict[str, Any],
    *,
    owner_id: str | None,
    project_id: str,
) -> None:
    parent_id = _lineage_parent_id(conversation)
    if parent_id is None:
        return
    memory_id = str(conversation.get("id", ""))
    if parent_id == memory_id:
        raise ValueError("lineage_self_link: a memory cannot reference itself as parent")

    store = _runtime().metadata_store
    parent = store.get(parent_id)
    if parent is None:
        raise ValueError("lineage_parent_not_found: parent memory does not exist")
    if not _conversation_authorized(parent, owner_id, project_id):
        raise ValueError("lineage_parent_not_accessible: parent memory is outside the authorized project")

    visited = {memory_id}
    current: Any = parent
    for _ in range(_MAX_LINEAGE_VALIDATION_DEPTH):
        current_id = str(current.get("id", "")) if isinstance(current, dict) else ""
        if current_id in visited:
            raise ValueError("lineage_cycle: parent lineage contains a cycle")
        visited.add(current_id)
        ancestor_id = _lineage_parent_id(current)
        if ancestor_id is None:
            return
        current = store.get(ancestor_id)
        if current is None:
            raise ValueError("lineage_history_missing: parent lineage is incomplete")
        if not _conversation_authorized(current, owner_id, project_id):
            raise ValueError("lineage_history_not_accessible: parent lineage leaves the authorized project")
    raise ValueError(
        "lineage_depth_exceeded: lineage exceeds "
        f"{_MAX_LINEAGE_VALIDATION_DEPTH} ancestors"
    )


def _conversation_matches_filters(conversation: Any, filters: ConversationFilters) -> bool:
    if not isinstance(conversation, dict):
        return False
    if filters.source and str(conversation.get("source", "")) != filters.source:
        return False
    metadata = conversation.get("metadata", {})
    if filters.handoff_only and (
        not isinstance(metadata, dict) or not metadata.get("handoff_at")
    ):
        return False
    if filters.thread_id:
        if (
            not isinstance(metadata, dict)
            or str(metadata.get(ThreadMetadataKey.THREAD_ID, "")) != filters.thread_id
        ):
            return False
    if filters.source_client:
        if (
            not isinstance(metadata, dict)
            or str(metadata.get(HandoffProvenanceKey.SOURCE_CLIENT, ""))
            != filters.source_client
        ):
            return False
    if filters.source_session_id:
        if (
            not isinstance(metadata, dict)
            or str(metadata.get(HandoffProvenanceKey.SOURCE_SESSION_ID, ""))
            != filters.source_session_id
        ):
            return False
    if not _datetime_in_range(
        str(conversation.get("timestamp", "")),
        date_from=filters.date_from,
        date_to=filters.date_to,
        field_name="conversation.timestamp",
    ):
        return False
    if not filters.tags:
        return True
    conversation_tags = metadata.get("tags", []) if isinstance(metadata, dict) else []
    if not isinstance(conversation_tags, list):
        return False
    tag_set = {str(tag) for tag in conversation_tags if isinstance(tag, str)}
    return set(filters.tags).issubset(tag_set)


def _fact_owner_matches(fact: Any, owner_id: str | None) -> bool:
    if owner_id is None:
        return True
    if not isinstance(fact, dict):
        return False
    return str(fact.get("owner_id", "")) == owner_id


def _fact_project_matches(fact: Any, project_id: str | None) -> bool:
    if project_id is None:
        return True
    if not isinstance(fact, dict):
        return False
    fact_project_id = fact.get("project_id")
    if fact_project_id is None and project_id == LOCAL_DEFAULT_PROJECT_ID:
        return True
    return str(fact_project_id) == project_id


def _fact_allowed(fact: Any, owner_id: str | None, project_id: str | None) -> bool:
    if project_id is not None:
        return _fact_project_matches(fact, project_id)
    return _fact_owner_matches(fact, owner_id) and _fact_project_matches(fact, project_id)


def _resolve_project(
    *,
    owner_id: str | None,
    project_id: str | None,
    required_role: str,
) -> str:
    store = _runtime().metadata_store
    if project_id is None:
        if hasattr(store, "ensure_default_project"):
            project = store.ensure_default_project(owner_id)
            return str(project["id"])
        return _default_project_id(owner_id) if owner_id is not None else LOCAL_DEFAULT_PROJECT_ID

    project = _validate_project_id(project_id)
    if owner_id is None:
        if project != LOCAL_DEFAULT_PROJECT_ID:
            _record_audit_event(
                "project.access_denied",
                owner_id=None,
                project_id=project,
                outcome="denied",
                reason_code="anonymous_non_default_project",
                metadata={"required_role": required_role},
            )
            raise PermissionError("project access denied")
        return project
    if hasattr(store, "project_has_role"):
        if not store.project_has_role(project_id=project, user_id=owner_id, role=required_role):
            _record_audit_event(
                "project.access_denied",
                owner_id=owner_id,
                project_id=project,
                outcome="denied",
                reason_code="missing_project_role",
                metadata={"required_role": required_role},
            )
            raise PermissionError("project access denied")
    return project


def _detect_new_messages(
    existing: dict[str, Any], incoming: dict[str, Any]
) -> list[dict[str, Any]]:
    return _detect_append_delta(existing, incoming).messages


def _detect_append_delta(
    existing: dict[str, Any], incoming: dict[str, Any]
) -> _AppendDelta:
    existing_messages = existing.get("messages", [])
    incoming_messages = incoming.get("messages", [])
    if not isinstance(existing_messages, list) or not isinstance(incoming_messages, list):
        raise ValueError("duplicate_conflict: stored or incoming messages are invalid")
    existing_hashes = [str(message.get("hash", "")) for message in existing_messages]
    incoming_hashes = [str(message.get("hash", "")) for message in incoming_messages]
    if existing_hashes == incoming_hashes:
        return _AppendDelta(
            relation=_SnapshotRelation.EQUAL,
            messages=[],
            incoming_covers_updated_history=True,
        )
    if incoming_hashes[: len(existing_hashes)] == existing_hashes:
        return _AppendDelta(
            relation=_SnapshotRelation.APPEND,
            messages=list(incoming_messages[len(existing_hashes) :]),
            incoming_covers_updated_history=True,
        )
    if existing_hashes[: len(incoming_hashes)] == incoming_hashes:
        return _AppendDelta(
            relation=_SnapshotRelation.STALE,
            messages=[],
            incoming_covers_updated_history=False,
        )
    raise ValueError("duplicate_conflict: same thread has divergent message history")


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_message(role: str, text: str) -> str:
    digest = hashlib.sha256(f"{role}\n{text}".encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def hash_ordered_messages(messages: list[dict[str, Any]]) -> str:
    joined = "\n".join(str(message["hash"]) for message in messages)
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def normalize_conversation_json(
    payload: Any, *, source: str | None = None, strict_transcript: bool = False
) -> dict[str, Any]:
    """Normalize a conversation JSON object with default values."""
    now = _utc_now_iso()
    payload = _coerce_payload(payload, strict_transcript=strict_transcript)
    _enforce_payload_limits(payload)
    normalized = dict(payload)
    metadata = normalized.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    top_level_tags = normalized.pop("tags", None)
    if top_level_tags is not None and "tags" not in metadata:
        metadata["tags"] = top_level_tags

    top_level_thread_id = normalized.pop(ThreadMetadataKey.THREAD_ID.value, None)
    if top_level_thread_id is not None and ThreadMetadataKey.THREAD_ID.value not in metadata:
        metadata[ThreadMetadataKey.THREAD_ID.value] = top_level_thread_id

    if "messages" not in normalized and isinstance(normalized.get("conversation"), list):
        normalized["messages"] = normalized["conversation"]
    normalized.pop("conversation", None)

    messages = normalized.get("messages")
    if isinstance(messages, list):
        normalized["messages"] = _normalize_messages(messages)

    normalized.setdefault("id", str(uuid4()))
    normalized.setdefault("source", source or "unknown")
    normalized["source"] = _normalize_source(normalized.get("source"))
    normalized.setdefault("timestamp", now)
    normalized["timestamp"] = _validate_datetime_string(
        normalized["timestamp"], field_name="timestamp"
    )
    if "imported_at" not in metadata and isinstance(metadata.get("saved_at"), str):
        metadata["imported_at"] = metadata["saved_at"]
    _normalize_metadata_summary(metadata)
    metadata.setdefault("imported_at", now)
    metadata["imported_at"] = _validate_datetime_string(
        metadata["imported_at"], field_name="metadata.imported_at"
    )
    metadata["updated_at"] = now
    if not isinstance(normalized.get("messages"), list):
        raise ValueError("ambiguous input: messages must be an array")
    metadata["message_hashes"] = [str(message["hash"]) for message in normalized["messages"]]
    metadata["conversation_hash"] = hash_ordered_messages(normalized["messages"])
    normalized["metadata"] = metadata
    _normalize_thread_metadata(normalized)
    _normalize_handoff_provenance(normalized)
    _enforce_payload_limits(normalized)
    return normalized


def _coerce_payload(payload: Any, *, strict_transcript: bool) -> dict[str, Any]:
    if isinstance(payload, dict):
        if any(key in payload for key in ("messages", "conversation", "content", "tags")):
            if "content" in payload and "messages" not in payload and "conversation" not in payload:
                content = payload["content"]
                if isinstance(content, list):
                    normalized = dict(payload)
                    normalized["messages"] = content
                    normalized.pop("content", None)
                    return normalized
            return payload
        raise ValueError(
            "ambiguous input: object must include messages, conversation, content, or tags"
        )
    if isinstance(payload, str):
        if not strict_transcript:
            raise ValueError("raw transcript input requires strict_transcript=True")
        return {"messages": _parse_strict_transcript(payload)}
    raise ValueError("ambiguous input: expected object or strict raw transcript string")


def _normalize_metadata_summary(metadata: dict[str, Any]) -> None:
    if "summary" not in metadata:
        return
    summary = metadata["summary"]
    if not isinstance(summary, str):
        raise ValueError("metadata.summary must be a string")
    summary = " ".join(summary.strip().split())
    if not summary:
        metadata.pop("summary", None)
        return
    if len(summary) > _MAX_METADATA_SUMMARY_CHARS:
        raise ValueError(
            f"metadata.summary exceeds max length of {_MAX_METADATA_SUMMARY_CHARS} characters"
        )
    metadata["summary"] = summary


def _parse_strict_transcript(text: str) -> list[dict[str, str]]:
    if len(text.encode("utf-8")) > _MAX_RAW_TRANSCRIPT_BYTES:
        raise ValueError("raw transcript exceeds max_raw_transcript_bytes")
    messages: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    lines = text.splitlines()
    for line in lines:
        match = _TRANSCRIPT_LINE_RE.match(line)
        if match:
            role = _normalize_role(match.group(1))
            current = {"role": role, "text": match.group(2)}
            messages.append(current)
            continue
        if current is None:
            if line.strip():
                raise ValueError("ambiguous raw transcript before first speaker boundary")
            continue
        current["text"] += "\n" + line
    if not messages:
        raise ValueError("raw transcript did not contain any speaker boundaries")
    return messages


def _normalize_messages(messages: list[Any]) -> list[dict[str, Any]]:
    normalized_messages: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    for index, item in enumerate(messages):
        message = _normalize_message(item, index=index)
        if message["hash"] in seen_hashes:
            continue
        seen_hashes.add(message["hash"])
        normalized_messages.append(message)
    if not normalized_messages:
        raise ValueError("messages must contain at least one non-empty message")
    return normalized_messages


def _normalize_message(message: Any, *, index: int) -> dict[str, Any]:
    if not isinstance(message, dict):
        raise ValueError(f"messages[{index}] must be an object")
    normalized = dict(message)
    if "text" not in normalized and "content" in normalized:
        normalized["text"] = normalized["content"]
    normalized.pop("content", None)
    role = _normalize_role(normalized.get("role"))
    text = _normalize_text(normalized.get("text"), index=index)
    computed_hash = sha256_message(role, text)
    supplied_hash = normalized.get("hash")
    if supplied_hash is not None and supplied_hash != computed_hash:
        raise ValueError(f"messages[{index}].hash does not match server-computed hash")
    normalized["role"] = role
    normalized["text"] = text
    normalized["hash"] = computed_hash
    return normalized


def _normalize_role(role: Any) -> str:
    value = str(role).strip().lower()
    value = _ROLE_ALIASES.get(value, value)
    if value not in {"user", "assistant"}:
        raise ValueError(f"unknown message role: {role}")
    return value


def _normalize_source(source: Any) -> str:
    if not isinstance(source, str):
        raise ValueError("source must be a string")
    value = source.strip()
    if not value:
        raise ValueError("source must be non-empty")
    if len(value) > 128:
        raise ValueError("source exceeds max length 128")
    return value


def _validate_datetime_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an ISO-8601 datetime string")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 datetime") from exc
    return value


def _parse_filter_datetime(value: str | None, *, field_name: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 datetime") from exc
    return _aware_utc(parsed)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _datetime_in_range(
    value: str | None,
    *,
    date_from: str | None,
    date_to: str | None,
    field_name: str,
) -> bool:
    lower = _parse_filter_datetime(date_from, field_name="date_from")
    upper = _parse_filter_datetime(date_to, field_name="date_to")
    if lower is None and upper is None:
        return True
    if not value:
        return False
    parsed = _parse_filter_datetime(value, field_name=field_name)
    if parsed is None:
        return False
    if lower is not None and parsed < lower:
        return False
    return not (upper is not None and parsed > upper)


def _normalize_text(text: Any, *, index: int) -> str:
    if not isinstance(text, str):
        raise ValueError(f"messages[{index}].text must be a string")
    value = text.strip("\ufeff\r\n")
    if not value.strip():
        raise ValueError(f"messages[{index}].text must be non-empty")
    if len(value.encode("utf-8")) > _MAX_MESSAGE_BYTES:
        raise ValueError("message exceeds max_message_bytes")
    return value


def _enforce_payload_limits(payload: dict[str, Any]) -> None:
    payload_bytes = len(json_dumps(payload).encode("utf-8"))
    if payload_bytes > _MAX_PAYLOAD_BYTES:
        raise ValueError("payload exceeds max_payload_bytes")
    messages = payload.get("messages")
    if isinstance(messages, list) and len(messages) > _MAX_MESSAGES:
        raise ValueError("payload exceeds max_messages")
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        metadata_bytes = len(json_dumps(metadata).encode("utf-8"))
        if metadata_bytes > _MAX_METADATA_BYTES:
            raise ValueError("metadata exceeds max_metadata_bytes")


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _record_audit_event(
    event_type: str,
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
    memory_id: str | None = None,
    fact_id: str | None = None,
    outcome: str = "ok",
    reason_code: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    store = _runtime().metadata_store
    context = _AUDIT_CONTEXT.get()
    event = {
        "id": str(uuid4()),
        "event_type": event_type,
        "actor_id": owner_id,
        "project_id": project_id,
        "memory_id": memory_id,
        "fact_id": fact_id,
        "request_id": context.request_id,
        "source_surface": context.source_surface,
        "outcome": outcome,
        "reason_code": reason_code,
        "metadata": dict(metadata or {}),
        "created_at": _utc_now_iso(),
    }
    try:
        if hasattr(store, "append_audit_event"):
            store.append_audit_event(event)
            return
        events = getattr(store, "_audit_events", None)
        if not isinstance(events, list):
            events = []
            setattr(store, "_audit_events", events)
        events.append(event)
    except Exception:
        logger.warning(
            "Audit event persistence failed",
            extra={
                "event": "audit_event_persistence_failed",
                "audit_event_type": event_type,
                "outcome": outcome,
            },
            exc_info=True,
        )


def _audit_hash(value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _detect_sensitive_content(conversation_json: dict[str, Any]) -> list[dict[str, str]]:
    metadata = conversation_json.get("metadata")
    if isinstance(metadata, dict) and metadata.get("sensitive_content_approved") is True:
        return []

    findings: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for location, value in _sensitive_scan_strings(conversation_json):
        _extend_sensitive_findings(findings, seen, location=location, value=value)
        if len(findings) >= _MAX_SENSITIVE_FINDINGS:
            break
    return findings


def _sensitive_scan_strings(
    value: Any, *, location: str = "conversation"
) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield location, value
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _sensitive_scan_strings(item, location=f"{location}[{index}]")
        return
    if not isinstance(value, dict):
        return
    for key, item in value.items():
        key_name = _safe_sensitive_location_key(str(key))
        if key_name in _SENSITIVE_SCAN_EXCLUDED_KEYS:
            continue
        yield from _sensitive_scan_strings(item, location=f"{location}.{key_name}")


def _safe_sensitive_location_key(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_-]+", "_", value.strip().lower()).strip("_")
    return normalized[:48] or "field"


def _extend_sensitive_findings(
    findings: list[dict[str, str]],
    seen: set[tuple[str, str, str]],
    *,
    location: str,
    value: str,
) -> None:
    for reason_code, pattern in _SENSITIVE_CONTENT_PATTERNS:
        for match in pattern.finditer(value):
            _append_sensitive_finding(
                findings,
                seen,
                reason_code=reason_code,
                location=location,
                match_text=match.group(0),
            )
            if len(findings) >= _MAX_SENSITIVE_FINDINGS:
                return
    for match in _PAYMENT_CARD_RE.finditer(value):
        match_text = match.group(0)
        if _is_luhn_payment_card(match_text):
            _append_sensitive_finding(
                findings,
                seen,
                reason_code="pii.payment_card",
                location=location,
                match_text=match_text,
            )
            if len(findings) >= _MAX_SENSITIVE_FINDINGS:
                return


def _append_sensitive_finding(
    findings: list[dict[str, str]],
    seen: set[tuple[str, str, str]],
    *,
    reason_code: str,
    location: str,
    match_text: str,
) -> None:
    match_hash = _audit_hash(match_text)
    key = (reason_code, location, match_hash)
    if key in seen:
        return
    seen.add(key)
    findings.append(
        {
            "reason_code": reason_code,
            "location": location,
            "match_hash": match_hash,
        }
    )


def _is_luhn_payment_card(value: str) -> bool:
    digits = re.sub(r"\D", "", value)
    if not 13 <= len(digits) <= 19:
        return False
    if len(set(digits)) <= 1:
        return False
    total = 0
    double = False
    for char in reversed(digits):
        number = int(char)
        if double:
            number *= 2
            if number > 9:
                number -= 9
        total += number
        double = not double
    return total % 10 == 0


def validate_messages(
    conversation_json: Any,
    *,
    strict_transcript: bool = False,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> None:
    """Validate an ingestion payload and its scope without persisting it."""
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_WRITER
    )
    normalized = normalize_conversation_json(
        deepcopy(conversation_json), strict_transcript=strict_transcript
    )
    _stamp_owner(normalized, owner_id=owner_id)
    _stamp_project(normalized, project_id=effective_project_id)
    stamp_imported_session_identity(normalized)
    _scope_conversation_hash(normalized, project_id=effective_project_id)
    validate_json(normalized)
    _validate_lineage_parent(
        normalized,
        owner_id=owner_id,
        project_id=effective_project_id,
    )


def ingest_messages(
    conversation_json: Any,
    *,
    strict_transcript: bool = False,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_WRITER
    )
    # 0. Normalize
    with _ingestion_stage("normalize"):
        conversation_json = normalize_conversation_json(
            conversation_json, strict_transcript=strict_transcript
        )
        _stamp_owner(conversation_json, owner_id=owner_id)
        _stamp_project(conversation_json, project_id=effective_project_id)
        stamp_imported_session_identity(conversation_json)
        _scope_conversation_hash(conversation_json, project_id=effective_project_id)

    # 1. Validate JSON against schema
    with _ingestion_stage("validate_schema"):
        validate_json(conversation_json)

    _validate_lineage_parent(
        conversation_json,
        owner_id=owner_id,
        project_id=effective_project_id,
    )

    # 2. Enrich metadata topics from message text
    with _ingestion_stage("normalize", enrichment=True):
        enrich_topics(conversation_json)
        enrich_auto_tags(conversation_json)

    sensitive_findings = _detect_sensitive_content(conversation_json)
    if sensitive_findings:
        return _store_quarantined_memory(
            conversation_json,
            owner_id=owner_id,
            project_id=effective_project_id,
            findings=sensitive_findings,
        )

    with _ingestion_stage("dedupe_lookup"):
        conversation_hash = conversation_json["metadata"]["conversation_hash"]
        duplicate = _lookup_by_conversation_hash(conversation_hash, project_id=effective_project_id)
        duplicate_metadata_id = None
        if duplicate is not None and _conversation_allowed(
            duplicate, owner_id, effective_project_id
        ):
            duplicate_metadata_id = str(duplicate["id"])
            duplicate = _repair_retrieved_index_chunks(duplicate_metadata_id, duplicate)
            if _duplicate_index_is_complete(duplicate_metadata_id, duplicate):
                return _deduplicated_ingestion_result(
                    duplicate,
                    owner_id=owner_id,
                    project_id=effective_project_id,
                )
            # Incomplete duplicates continue through the existing repair path.
            conversation_json["id"] = duplicate_metadata_id

    existing_by_id = None
    store = _runtime().metadata_store
    if hasattr(store, "get"):
        existing_by_id = store.get(str(conversation_json.get("id", "")))
    if existing_by_id is not None and not _conversation_allowed(
        existing_by_id, owner_id, effective_project_id
    ):
        raise ValueError("unauthorized_update: conversation id already exists")
    if existing_by_id is not None and not _runtime().allow_trusted_appends:
        # If it's a duplicate by ID but not by hash, it's an unauthorized update.
        # But if it's the SAME hash (we already checked), it's fine.
        if _conversation_hash(existing_by_id) != conversation_hash:
            raise ValueError("unauthorized_update: conversation id already exists")

    same_thread = _lookup_same_thread(
        conversation_json, owner_id=owner_id, project_id=effective_project_id
    )
    if same_thread is not None:
        append_attempt = 0
        while True:
            append_delta = _detect_append_delta(same_thread, conversation_json)
            if append_delta.relation is _SnapshotRelation.STALE:
                return _stale_snapshot_ingestion_result(
                    same_thread,
                    owner_id=owner_id,
                    project_id=effective_project_id,
                )
            if append_delta.relation is _SnapshotRelation.EQUAL:
                if duplicate_metadata_id is None:
                    return _deduplicated_ingestion_result(
                        same_thread,
                        owner_id=owner_id,
                        project_id=effective_project_id,
                    )
                start_index = 0
                new_messages = []
                updated = same_thread
                indexing_messages = updated.get("messages", [])
                with _ingestion_stage("chunk", message_count=len(indexing_messages)):
                    chunks = chunk_selected_messages(
                        updated, indexing_messages, start_index=0
                    )
                _attach_index_chunks(updated, chunks)
                provider = str(
                    _runtime().health_state.get("metadata_provider") or "unknown"
                )
                with _ingestion_stage("metadata_insert", metadata_provider=provider):
                    store.insert(updated)
                break

            new_messages = append_delta.messages
            start_index = len(same_thread.get("messages", []))
            updated = _append_conversation(
                same_thread,
                conversation_json,
                new_messages,
                incoming_covers_updated_history=(
                    append_delta.incoming_covers_updated_history
                ),
            )
            enrich_topics(updated)
            enrich_auto_tags(updated)
            chunk_start_index = _next_chunk_index(
                updated, fallback_start_index=start_index
            )
            with _ingestion_stage("chunk", message_count=len(new_messages)):
                chunks = chunk_selected_messages(
                    updated, new_messages, start_index=chunk_start_index
                )
            _extend_index_chunks(updated, chunks)
            try:
                _persist_appended_conversation(same_thread, updated, new_messages)
            except ConcurrentAppendError as exc:
                append_attempt += 1
                if append_attempt >= _MAX_APPEND_ATTEMPTS:
                    raise ValueError(
                        "concurrent_append_conflict: retry import"
                    ) from exc
                refreshed = _lookup_same_thread(
                    conversation_json,
                    owner_id=owner_id,
                    project_id=effective_project_id,
                )
                if refreshed is None:
                    raise ValueError(
                        "concurrent_append_conflict: conversation no longer available"
                    ) from exc
                same_thread = refreshed
                continue

            _attach_generated_summaries(
                updated,
                owner_id=owner_id,
                project_id=effective_project_id,
            )
            try:
                _persist_appended_conversation(updated, updated, [])
            except ConcurrentAppendError:
                # A later compatible append already owns the current transcript.
                # Never overwrite it merely to refresh derived summary metadata.
                pass
            break

        try:
            embeddings = embed_chunks(
                chunks,
                project_id=effective_project_id,
                owner_id=owner_id,
                conversation=updated,
            )
            store_vectors(str(updated["id"]), embeddings, replace=(start_index == 0))
            _mark_chunks_indexed(str(updated["id"]), chunks, updated)
        except Exception:
            _mark_chunks_indexing_failed(str(updated["id"]), chunks, updated)
            raise
        if new_messages:
            with _ingestion_stage("fact_extract", message_count=len(new_messages)):
                _store_facts_for_messages(
                    updated,
                    new_messages,
                    start_message_index=start_index,
                )
                graph_counts = _store_graph_for_messages(
                    updated,
                    new_messages,
                    start_message_index=start_index,
                )
        else:
            graph_counts = {"entities": 0, "relationships": 0}
        logger.info(
            "Conversation inserted",
            extra={
                "event": "conversation_inserted",
                "operation": "memory_insert",
                "conversation_id": str(updated["id"]),
                "deduplicated": not bool(new_messages),
                "appended_messages": len(new_messages),
                "embedded_chunks": len(chunks),
            },
        )
        result = {
            "status": "ok",
            "id": str(updated["id"]),
            "deduplicated": not bool(new_messages),
            "appended_messages": len(new_messages),
            "embedded_chunks": len(chunks),
            "chunks": len(chunks),
        }
        _record_audit_event(
            "memory.inserted",
            owner_id=owner_id,
            project_id=effective_project_id,
            memory_id=str(updated["id"]),
            metadata={
                "deduplicated": not bool(new_messages),
                "appended_messages": len(new_messages),
                "embedded_chunks": len(chunks),
                "memory_status": _memory_status(updated),
            },
        )
        return _with_graph_counts(result, graph_counts)

    # Generate summaries only after append detection. Trusted appends summarize
    # the fully combined conversation in the branch above, so summarizing the
    # incoming transcript here would write the same derived identities twice.
    _attach_generated_summaries(
        conversation_json,
        owner_id=owner_id,
        project_id=effective_project_id,
    )

    # 3. Chunk messages
    with _ingestion_stage("chunk", message_count=len(conversation_json.get("messages", []))):
        chunks = chunk_messages(conversation_json)
    _attach_index_chunks(conversation_json, chunks)

    # 4. Store metadata with pending chunks before embedding. Exact duplicates
    # already have metadata; retries should re-index without attempting a second
    # primary-key insert.
    if duplicate_metadata_id is None:
        metadata_id, inserted = _insert_new_conversation(conversation_json)
    else:
        metadata_id, inserted = duplicate_metadata_id, False

    # 5. Embed and write vectors
    try:
        embeddings = embed_chunks(
            chunks,
            project_id=effective_project_id,
            owner_id=owner_id,
            conversation=conversation_json,
        )
        store_vectors(metadata_id, embeddings, replace=not inserted)
        _mark_chunks_indexed(metadata_id, chunks, conversation_json)
    except Exception:
        _mark_chunks_indexing_failed(metadata_id, chunks, conversation_json)
        raise
    if inserted:
        with _ingestion_stage("fact_extract"):
            _store_facts_for_conversation(conversation_json)
            graph_counts = _store_graph_for_conversation(conversation_json)
    else:
        graph_counts = {"entities": 0, "relationships": 0}

    logger.info(
        "Conversation inserted",
        extra={
            "event": "conversation_inserted",
            "operation": "memory_insert",
            "conversation_id": metadata_id,
            "deduplicated": not inserted,
            "embedded_chunks": len(chunks),
        },
    )

    # 6. Return stored object
    result = {
        "status": "ok",
        "id": metadata_id,
        "deduplicated": not inserted,
        "appended_messages": 0,
        "embedded_chunks": len(chunks),
        "chunks": len(chunks),
    }
    _record_audit_event(
        "memory.inserted",
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_id=metadata_id,
        metadata={
            "deduplicated": not inserted,
            "appended_messages": 0,
            "embedded_chunks": len(chunks),
            "memory_status": _memory_status(conversation_json),
        },
    )
    return _with_graph_counts(result, graph_counts)


def _deduplicated_ingestion_result(
    conversation: dict[str, Any],
    *,
    owner_id: str | None,
    project_id: str,
) -> dict[str, Any]:
    memory_id = str(conversation["id"])
    provider = str(_runtime().health_state.get("vector_provider") or "unknown")
    metrics.increment(
        "memory_ingestion_duplicate_short_circuits_total",
        vector_provider=provider,
    )
    logger.info(
        "Conversation deduplicated without indexing work",
        extra={
            "event": "conversation_deduplicated",
            "operation": "memory_insert",
            "conversation_id": memory_id,
            "deduplicated": True,
            "appended_messages": 0,
            "embedded_chunks": 0,
        },
    )
    result = {
        "status": "ok",
        "id": memory_id,
        "deduplicated": True,
        "appended_messages": 0,
        "embedded_chunks": 0,
        "chunks": 0,
    }
    _record_audit_event(
        "memory.inserted",
        owner_id=owner_id,
        project_id=project_id,
        memory_id=memory_id,
        metadata={
            "deduplicated": True,
            "appended_messages": 0,
            "embedded_chunks": 0,
            "memory_status": _memory_status(conversation),
        },
    )
    return _with_graph_counts(result, {"entities": 0, "relationships": 0})


def _store_review_memory(
    conversation_json: dict[str, Any],
    *,
    owner_id: str | None,
    project_id: str,
    memory_status: str,
    received_at_key: str,
    return_status: str,
    audit_event_type: str,
    audit_outcome: str,
    audit_reason_code: str | None = None,
    audit_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    metadata = _ensure_metadata(conversation_json)
    metadata["memory_status"] = memory_status
    metadata[received_at_key] = _utc_now_iso()

    store = _runtime().metadata_store
    existing_by_id = (
        store.get(str(conversation_json.get("id", ""))) if hasattr(store, "get") else None
    )
    if existing_by_id is not None and not _conversation_authorized(
        existing_by_id, owner_id, project_id
    ):
        raise ValueError("unauthorized_update: conversation id already exists")
    if (
        existing_by_id is not None
        and _conversation_hash(existing_by_id) != metadata["conversation_hash"]
    ):
        raise ValueError("unauthorized_update: conversation id already exists")

    memory_id, inserted = _insert_new_conversation(conversation_json)
    audit_payload = {
        "memory_status": memory_status,
        "inserted": inserted,
        "embedded_chunks": 0,
    }
    if audit_metadata:
        audit_payload.update(audit_metadata)
    _record_audit_event(
        audit_event_type,
        owner_id=owner_id,
        project_id=project_id,
        memory_id=memory_id,
        outcome=audit_outcome,
        reason_code=audit_reason_code,
        metadata=audit_payload,
    )
    return {
        "status": return_status,
        "id": memory_id,
        "memory_status": memory_status,
        "inserted": inserted,
        "chunks": 0,
    }


def _stale_snapshot_ingestion_result(
    conversation: dict[str, Any],
    *,
    owner_id: str | None,
    project_id: str,
) -> dict[str, Any]:
    memory_id = str(conversation["id"])
    logger.info(
        "Stale conversation snapshot ignored",
        extra={
            "event": "conversation_snapshot_stale",
            "operation": "memory_insert",
            "conversation_id": memory_id,
        },
    )
    _record_audit_event(
        "memory.inserted",
        owner_id=owner_id,
        project_id=project_id,
        memory_id=memory_id,
        metadata={
            "deduplicated": False,
            "stale": True,
            "appended_messages": 0,
            "embedded_chunks": 0,
            "memory_status": _memory_status(conversation),
        },
    )
    return {
        "status": "ok",
        "id": memory_id,
        "deduplicated": False,
        "stale": True,
        "appended_messages": 0,
        "embedded_chunks": 0,
        "chunks": 0,
        "facts": 0,
        "graph_entities": 0,
        "graph_relationships": 0,
    }


def _store_quarantined_memory(
    conversation_json: dict[str, Any],
    *,
    owner_id: str | None,
    project_id: str,
    findings: list[dict[str, str]],
) -> dict[str, Any]:
    reason_codes = _unique_strings([finding["reason_code"] for finding in findings])
    metadata = _ensure_metadata(conversation_json)
    metadata["quarantine_reason_codes"] = reason_codes
    metadata["quarantine_findings"] = findings
    result = _store_review_memory(
        conversation_json,
        owner_id=owner_id,
        project_id=project_id,
        memory_status=_MEMORY_STATUS_QUARANTINED,
        received_at_key="quarantine_received_at",
        return_status="quarantined",
        audit_event_type="memory.quarantined",
        audit_outcome="quarantined",
        audit_reason_code="sensitive_content",
        audit_metadata={
            "reason_codes": reason_codes,
            "finding_count": len(findings),
        },
    )
    result["quarantine_reason_codes"] = reason_codes
    return result


def store_pending_review_memory(
    conversation_json: Any,
    *,
    strict_transcript: bool = False,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_WRITER
    )
    conversation_json = normalize_conversation_json(
        conversation_json, strict_transcript=strict_transcript
    )
    _stamp_owner(conversation_json, owner_id=owner_id)
    _stamp_project(conversation_json, project_id=effective_project_id)
    _scope_conversation_hash(conversation_json, project_id=effective_project_id)
    validate_json(conversation_json)
    enrich_topics(conversation_json)
    enrich_auto_tags(conversation_json)
    sensitive_findings = _detect_sensitive_content(conversation_json)
    if sensitive_findings:
        return _store_quarantined_memory(
            conversation_json,
            owner_id=owner_id,
            project_id=effective_project_id,
            findings=sensitive_findings,
        )
    return _store_review_memory(
        conversation_json,
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_status=_MEMORY_STATUS_PENDING_REVIEW,
        received_at_key="pending_review_received_at",
        return_status="pending_review",
        audit_event_type="memory.inserted",
        audit_outcome="pending_review",
    )


def approve_pending_memory(
    memory_id: str, *, owner_id: str | None = None, project_id: str | None = None
) -> dict[str, Any]:
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_WRITER
    )
    conversation = _runtime().metadata_store.get(memory_id)
    if not _conversation_authorized(conversation, owner_id, effective_project_id):
        _record_audit_event(
            "memory.approved",
            owner_id=owner_id,
            project_id=effective_project_id,
            memory_id=memory_id,
            outcome="not_found",
            reason_code="not_visible",
        )
        return {"status": "not_found", "id": memory_id}
    review_status = _memory_status(conversation)
    if review_status not in _REVIEWABLE_MEMORY_STATUSES:
        _record_audit_event(
            "memory.approved",
            owner_id=owner_id,
            project_id=effective_project_id,
            memory_id=memory_id,
            outcome="error",
            reason_code="memory_not_pending_review",
            metadata={"memory_status": _memory_status(conversation)},
        )
        return {
            "status": "error",
            "error_code": "memory_not_pending_review",
            "error_message": "memory is not pending review",
            "id": memory_id,
            "memory_status": _memory_status(conversation),
        }
    assert isinstance(conversation, dict)
    metadata = _ensure_metadata(conversation)
    metadata["memory_status"] = _MEMORY_STATUS_ACTIVE
    metadata["approved_at"] = _utc_now_iso()
    metadata["review_status_before_approval"] = review_status
    if metadata.get("quarantine_reason_codes"):
        metadata["quarantine_reviewed_at"] = metadata["approved_at"]
        metadata["quarantine_decision"] = "approved"
        metadata["sensitive_content_approved"] = True
    metadata.setdefault("save_intent", "user_confirmed")
    _runtime().metadata_store.insert(conversation)
    result = ingest_messages(conversation, owner_id=owner_id, project_id=effective_project_id)
    _store_facts_for_conversation(conversation)
    _store_graph_for_conversation(conversation)
    result["memory_status"] = _MEMORY_STATUS_ACTIVE
    _record_audit_event(
        "memory.approved",
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_id=memory_id,
        metadata={
            "memory_status": _MEMORY_STATUS_ACTIVE,
            "review_status_before_approval": review_status,
        },
    )
    return result


def reject_pending_memory(
    memory_id: str, *, owner_id: str | None = None, project_id: str | None = None
) -> dict[str, Any]:
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_WRITER
    )
    conversation = _runtime().metadata_store.get(memory_id)
    if not _conversation_authorized(conversation, owner_id, effective_project_id):
        _record_audit_event(
            "memory.rejected",
            owner_id=owner_id,
            project_id=effective_project_id,
            memory_id=memory_id,
            outcome="not_found",
            reason_code="not_visible",
        )
        return {"status": "not_found", "id": memory_id}
    if _memory_status(conversation) not in _REVIEWABLE_MEMORY_STATUSES:
        _record_audit_event(
            "memory.rejected",
            owner_id=owner_id,
            project_id=effective_project_id,
            memory_id=memory_id,
            outcome="error",
            reason_code="memory_not_pending_review",
            metadata={"memory_status": _memory_status(conversation)},
        )
        return {
            "status": "error",
            "error_code": "memory_not_pending_review",
            "error_message": "memory is not pending review",
            "id": memory_id,
            "memory_status": _memory_status(conversation),
        }
    assert isinstance(conversation, dict)
    metadata = _ensure_metadata(conversation)
    review_status = _memory_status(conversation)
    metadata["memory_status"] = _MEMORY_STATUS_REJECTED
    metadata["rejected_at"] = _utc_now_iso()
    metadata["review_status_before_rejection"] = review_status
    if metadata.get("quarantine_reason_codes"):
        metadata["quarantine_reviewed_at"] = metadata["rejected_at"]
        metadata["quarantine_decision"] = "rejected"
    _runtime().metadata_store.insert(conversation)
    _record_audit_event(
        "memory.rejected",
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_id=memory_id,
        metadata={"memory_status": _MEMORY_STATUS_REJECTED},
    )
    return {"status": "ok", "id": memory_id, "memory_status": _MEMORY_STATUS_REJECTED}


def _is_fully_indexed(metadata_id: str) -> bool:
    runtime = _runtime()
    # Always re-index for in-memory store to ensure consistency after restart
    if runtime.health_state.get("vector_provider") == "memory":
        return False

    store = runtime.metadata_store
    if hasattr(store, "is_fully_indexed"):
        return store.is_fully_indexed(metadata_id)
    # Default to False to ensure indexing if we can't check
    return False


def _duplicate_index_is_complete(
    memory_id: str,
    conversation: dict[str, Any],
) -> bool:
    manifest = _index_chunk_manifest(conversation)
    if not manifest or any(
        chunk.get(IndexChunkField.INDEX_STATE.value) != IndexState.INDEXED.value
        for chunk in manifest
    ):
        return False

    expected_chunk_ids = {
        str(chunk.get(IndexChunkField.CHUNK_ID.value) or "") for chunk in manifest
    }
    if "" in expected_chunk_ids:
        return _is_fully_indexed(memory_id)

    getter = getattr(_runtime().vector_store, "get_indexed_chunk_ids", None)
    if callable(getter):
        return expected_chunk_ids.issubset(_vector_indexed_chunk_ids(memory_id))
    return _is_fully_indexed(memory_id)


def _repair_retrieved_index_chunks(memory_id: str, conversation: dict[str, Any]) -> dict[str, Any]:
    if not _has_pending_index_chunks(conversation):
        return conversation

    indexed_chunk_ids = _vector_indexed_chunk_ids(memory_id)
    chunks = (
        _manifest_chunks_for_index_repair(conversation, indexed_chunk_ids=indexed_chunk_ids)
        if indexed_chunk_ids
        else []
    )
    if not chunks and _is_fully_indexed(memory_id):
        chunks = _manifest_chunks_for_index_repair(conversation)
    if not chunks:
        return conversation

    _mark_chunks_indexed(memory_id, chunks, conversation)
    refreshed = _runtime().metadata_store.get(memory_id)
    return refreshed if isinstance(refreshed, dict) else conversation


def _has_pending_index_chunks(conversation: dict[str, Any]) -> bool:
    return any(
        chunk.get(IndexChunkField.INDEX_STATE.value) == IndexState.PENDING.value
        for chunk in _index_chunk_manifest(conversation)
    )


def _vector_indexed_chunk_ids(memory_id: str) -> set[str]:
    getter = getattr(_runtime().vector_store, "get_indexed_chunk_ids", None)
    if not callable(getter):
        return set()
    try:
        chunk_ids = getter(memory_id)
        if not isinstance(chunk_ids, (list, tuple, set)):
            return set()
        return {str(chunk_id) for chunk_id in chunk_ids if str(chunk_id)}
    except Exception as exc:
        logger.warning(
            "Unable to inspect indexed vector chunks for memory %s: %s",
            memory_id,
            type(exc).__name__,
        )
        return set()


def _manifest_chunks_for_index_repair(
    conversation: dict[str, Any], *, indexed_chunk_ids: set[str] | None = None
) -> list[dict[str, Any]]:
    chunk_ids = sorted(indexed_chunk_ids) if indexed_chunk_ids else []
    targets = IndexChunkIdentitySet.from_chunk_ids(chunk_ids)
    indexed_by_chunk_index = index_chunk_ids_by_chunk_index(chunk_ids)
    chunks: list[dict[str, Any]] = []
    memory_id = str(conversation.get("id", ""))
    for fallback_index, item in enumerate(_index_chunk_manifest(conversation)):
        if indexed_chunk_ids and not targets.matches(item):
            continue
        chunk = _manifest_chunk_for_index_repair(
            memory_id,
            item,
            fallback_index=fallback_index,
            indexed_by_chunk_index=indexed_by_chunk_index,
        )
        if chunk is not None:
            chunks.append(chunk)
    return chunks


def _index_chunk_manifest(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    metadata = conversation.get("metadata")
    index_chunks = (
        metadata.get(MetadataField.INDEX_CHUNKS.value) if isinstance(metadata, dict) else None
    )
    if not isinstance(index_chunks, list):
        return []
    return [chunk for chunk in index_chunks if isinstance(chunk, dict)]


def _manifest_chunk_for_index_repair(
    memory_id: str,
    item: dict[str, Any],
    *,
    fallback_index: int,
    indexed_by_chunk_index: Mapping[int, str],
) -> dict[str, Any] | None:
    chunk_index = _manifest_chunk_index(item, fallback_index=fallback_index)
    if chunk_index is None:
        return None
    chunk_id = (
        str(item.get(IndexChunkField.CHUNK_ID.value) or "")
        or indexed_by_chunk_index.get(chunk_index)
        or _legacy_manifest_chunk_id(memory_id, chunk_index, item)
    )
    return {
        IndexChunkField.CHUNK_ID.value: chunk_id,
        IndexChunkField.CHUNK_INDEX.value: chunk_index,
        IndexChunkField.MESSAGE_HASH.value: str(item.get(IndexChunkField.MESSAGE_HASH.value, "")),
        IndexChunkField.ROLE.value: str(item.get(IndexChunkField.ROLE.value, "")),
        IndexChunkField.TEXT.value: str(item.get(IndexChunkField.TEXT.value, "")),
        IndexChunkField.INDEX_STATE.value: str(
            item.get(IndexChunkField.INDEX_STATE.value, IndexState.PENDING.value)
        ),
    }


def _manifest_chunk_index(item: Mapping[str, Any], *, fallback_index: int) -> int | None:
    value = item.get(IndexChunkField.CHUNK_INDEX.value, fallback_index)
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _legacy_manifest_chunk_id(memory_id: str, chunk_index: int, item: Mapping[str, Any]) -> str:
    message_hash = str(item.get(IndexChunkField.MESSAGE_HASH.value, "")).strip()
    if message_hash:
        return f"{memory_id}:{chunk_index}:{message_hash}"
    return f"{memory_id}:{chunk_index}"


def _mark_chunks_indexed(
    metadata_id: str, chunks: list[dict[str, Any]], conversation: dict[str, Any] | None = None
) -> None:
    if conversation is not None:
        _set_index_chunks_state(conversation, chunks, IndexState.INDEXED)
    store = _runtime().metadata_store
    if hasattr(store, "mark_chunks_indexed"):
        store.mark_chunks_indexed(
            metadata_id, [str(chunk[IndexChunkField.CHUNK_ID.value]) for chunk in chunks]
        )
    elif conversation is not None and hasattr(store, "insert"):
        store.insert(conversation)


def _mark_chunks_indexing_failed(
    metadata_id: str, chunks: list[dict[str, Any]], conversation: dict[str, Any] | None = None
) -> None:
    if conversation is not None:
        _set_index_chunks_state(conversation, chunks, IndexState.FAILED)
    store = _runtime().metadata_store
    if hasattr(store, "mark_chunks_indexing_failed"):
        store.mark_chunks_indexing_failed(
            metadata_id, [str(chunk[IndexChunkField.CHUNK_ID.value]) for chunk in chunks]
        )
    elif conversation is not None and hasattr(store, "insert"):
        store.insert(conversation)


def _set_index_chunks_state(
    conversation: dict[str, Any], chunks: list[dict[str, Any]], state: IndexState
) -> None:
    for chunk in chunks:
        chunk[IndexChunkField.INDEX_STATE.value] = state.value
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        conversation["metadata"] = metadata
    existing = metadata.get(MetadataField.INDEX_CHUNKS.value)
    if not isinstance(existing, list):
        _attach_index_chunks(conversation, chunks)
        return
    target_ids = [str(chunk[IndexChunkField.CHUNK_ID.value]) for chunk in chunks]
    targets = IndexChunkIdentitySet.from_chunk_ids(target_ids)
    chunk_id_by_index = index_chunk_ids_by_chunk_index(target_ids)
    present_ids: set[str] = set()
    present_indexes: set[int] = set()
    for item in existing:
        if not isinstance(item, dict):
            continue
        chunk_id = str(item.get(IndexChunkField.CHUNK_ID.value, ""))
        if targets.matches(item):
            chunk_index = _manifest_chunk_index(item, fallback_index=-1)
            if not chunk_id and chunk_index is not None and chunk_index in chunk_id_by_index:
                chunk_id = chunk_id_by_index[chunk_index]
                item[IndexChunkField.CHUNK_ID.value] = chunk_id
            matching_chunk = next(
                (
                    chunk
                    for chunk in chunks
                    if str(chunk[IndexChunkField.CHUNK_ID.value]) == chunk_id
                ),
                None,
            )
            if matching_chunk is not None:
                item[IndexChunkField.CHUNK_INDEX.value] = int(
                    matching_chunk[IndexChunkField.CHUNK_INDEX.value]
                )
                item[IndexChunkField.MESSAGE_HASH.value] = str(
                    matching_chunk[IndexChunkField.MESSAGE_HASH.value]
                )
                item[IndexChunkField.ROLE.value] = str(matching_chunk[IndexChunkField.ROLE.value])
                item[IndexChunkField.TEXT.value] = str(matching_chunk[IndexChunkField.TEXT.value])
            item[IndexChunkField.INDEX_STATE.value] = state.value
            if chunk_id:
                present_ids.add(chunk_id)
            if chunk_index is not None:
                present_indexes.add(chunk_index)
    missing = [
        chunk
        for chunk in chunks
        if str(chunk[IndexChunkField.CHUNK_ID.value]) not in present_ids
        and int(chunk[IndexChunkField.CHUNK_INDEX.value]) not in present_indexes
    ]
    if missing:
        _extend_index_chunks(conversation, missing)


def reindex_stored_conversations(
    *, limit: int | None = None, project_id: str | None = None, include_inactive: bool = False
) -> dict[str, Any]:
    if limit is not None and int(limit) < 1:
        raise ValueError("limit must be a positive integer")
    if project_id is not None:
        project_id = _validate_project_id(project_id)
    store = _runtime().metadata_store
    if not hasattr(store, "list_conversations"):
        raise NotImplementedError("metadata store does not support conversation reindex")

    runtime = _runtime()
    vector_health = runtime.vector_store.health() if hasattr(runtime.vector_store, "health") else {}
    replace_existing = (
        _vector_row_count(
            vector_store=runtime.vector_store,
            vector_health=vector_health,
        )
        != 0
    )
    conversations = store.list_conversations(limit=limit, project_id=project_id)
    reindexed = 0
    chunks_reindexed = 0
    skipped = 0
    failures: list[dict[str, str]] = []
    for conversation in conversations:
        memory_id = str(conversation.get("id", ""))
        chunks: list[dict[str, Any]] = []
        try:
            if not include_inactive and not _conversation_is_active(conversation):
                skipped += 1
                continue
            if project_id is not None and not _conversation_project_matches(
                conversation, project_id
            ):
                skipped += 1
                continue
            owner_id = _owner_id_from_conversation(conversation)
            conversation_project_id = _project_id_from_conversation(conversation)
            with _ingestion_stage(
                "chunk",
                message_count=len(conversation.get("messages", [])),
                reindex=True,
            ):
                chunks = chunk_messages(conversation)
            embeddings = embed_chunks(
                chunks,
                project_id=conversation_project_id,
                owner_id=owner_id,
                conversation=conversation,
            )
            store_vectors(memory_id, embeddings, replace=replace_existing)
            _mark_chunks_indexed(memory_id, chunks, conversation)
            reindexed += 1
            chunks_reindexed += len(chunks)
        except Exception as exc:
            if chunks:
                _mark_chunks_indexing_failed(memory_id, chunks, conversation)
            failures.append({"id": memory_id, "error": str(exc)})
    return {
        "status": "ok" if not failures else "error",
        "total": len(conversations),
        "reindexed": reindexed,
        "chunks": chunks_reindexed,
        "skipped": skipped,
        "failed": len(failures),
        "failures": failures,
    }


def search(
    query: str,
    top_k: int = 5,
    result_mode: str = SearchResultMode.CHUNKS.value,
    owner_id: str | None = None,
    project_id: str | None = None,
    memory_status: str = _MEMORY_STATUS_ACTIVE,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    tags: Sequence[str] | None = None,
    thread_id: str | None = None,
    handoff_only: bool = False,
    source_client: str | None = None,
    source_session_id: str | None = None,
    include_query_plan: bool = False,
    _query_plan: RetrievalQueryPlan | None = None,
) -> dict[str, Any]:
    _validate_result_mode(result_mode)
    status_filter = _validate_memory_status_filter(memory_status)
    runtime = _runtime()
    query_plan = _query_plan or plan_retrieval_query(
        query,
        explicit_filters={
            "source": source,
            "date_from": date_from,
            "date_to": date_to,
            "tags": tags,
            "thread_id": thread_id,
            "handoff_only": handoff_only,
            "source_client": source_client,
            "source_session_id": source_session_id,
        },
        planner=runtime.query_planner,
        planner_timeout_seconds=runtime.query_planner_timeout_seconds,
    )
    filters = ConversationFilters.from_options(**query_plan.filters.model_dump())
    semantic_query = query_plan.semantic_query
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_READER
    )
    query_vector = runtime.embedding_provider.embed_texts([semantic_query])[0]
    candidate_multiplier = max(
        1, int(getattr(runtime, "retrieval_candidate_multiplier", _SEARCH_CANDIDATE_MULTIPLIER))
    )
    vector_filters = _vector_search_filters(
        owner_id=owner_id,
        requested_project_id=project_id,
        effective_project_id=effective_project_id,
        memory_status=status_filter,
        filters=filters,
    )
    vector_provider = str(runtime.health_state.get("vector_provider") or "unknown")
    started = time.perf_counter()
    matches, vector_filter_diagnostics = _filtered_vector_candidates(
        runtime=runtime,
        query_vector=query_vector,
        top_k=top_k,
        candidate_multiplier=candidate_multiplier,
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_status=status_filter,
        conversation_filters=filters,
        vector_filters=vector_filters,
    )
    metrics.observe(
        "memory_vector_search_duration_ms",
        (time.perf_counter() - started) * 1000,
        provider=vector_provider,
    )

    ids = [str(match["memory_id"]) for match in matches]
    preserve_configured_candidate_limits = (
        filters.has_filters or status_filter != _MEMORY_STATUS_ACTIVE
    )
    keyword_candidate_limit = _adaptive_candidate_limit(
        configured_limit=runtime.retrieval_keyword_candidate_limit,
        top_k=top_k,
        candidate_multiplier=candidate_multiplier,
        preserve_configured_limit=preserve_configured_candidate_limits,
    )
    fact_candidate_limit = _adaptive_candidate_limit(
        configured_limit=runtime.retrieval_fact_candidate_limit,
        top_k=top_k,
        candidate_multiplier=candidate_multiplier,
        preserve_configured_limit=preserve_configured_candidate_limits,
    )
    keyword_conversations = _keyword_conversations(
        runtime.metadata_store,
        semantic_query,
        enabled=runtime.retrieval_keyword_enabled,
        limit=keyword_candidate_limit,
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_status=status_filter,
        filters=filters,
    )
    ids.extend(
        str(conversation["id"]) for conversation in keyword_conversations if "id" in conversation
    )
    ids = _unique_strings(ids)
    conversations = runtime.metadata_store.get_many(ids)
    conversations = {
        memory_id: enriched
        for memory_id, conversation in conversations.items()
        if (enriched := _with_generated_summary_metadata(conversation)) is not None
    }
    for conversation in keyword_conversations:
        memory_id = str(conversation.get("id", ""))
        if memory_id and memory_id not in conversations:
            conversations[memory_id] = (
                _with_generated_summary_metadata(conversation) or conversation
            )

    dense_rows: list[dict[str, Any]] = []
    for match in matches:
        memory_id = str(match["memory_id"])
        score = float(match["score"])
        conversation = conversations.get(memory_id)
        if not _conversation_visible(conversation, owner_id, effective_project_id, status_filter):
            continue
        if not _conversation_matches_filters(conversation, filters):
            continue
        row = {
            "id": memory_id,
            "score": score,
            "chunk_index": int(match["chunk_index"]),
            "role": match["role"],
            "text": match["text"],
            "conversation": conversation,
        }
        if _passes_retrieval_threshold(
            query=semantic_query,
            row=row,
            threshold=runtime.retrieval_vector_score_threshold,
        ):
            dense_rows.append(row)

    lexical_rows: list[dict[str, Any]] = []
    for conversation in keyword_conversations:
        memory_id = str(conversation.get("id", ""))
        if not memory_id:
            continue
        if not _conversation_visible(conversation, owner_id, effective_project_id, status_filter):
            continue
        if not _conversation_matches_filters(conversation, filters):
            continue
        row = _keyword_result_row(
            conversation,
            score=runtime.retrieval_vector_score_threshold,
            query=semantic_query,
        )
        lexical_rows.append(row)

    if query_plan.intent == RetrievalIntent.HISTORICAL_USER_QUESTIONS:
        graph_rows: list[dict[str, Any]] = []
        graph_diagnostics = {"enabled": False, "candidate_count": 0}
        fact_rows: list[dict[str, Any]] = []
    else:
        graph_rows, graph_diagnostics = _graph_candidate_rows(
            query=semantic_query,
            owner_id=owner_id,
            project_id=effective_project_id,
            existing_keys=set(),
            score=runtime.retrieval_vector_score_threshold,
            limit=top_k,
        )
        fact_rows = _fact_candidate_rows(
            semantic_query,
            owner_id=owner_id,
            project_id=effective_project_id,
            memory_status=status_filter,
            filters=filters,
            limit=fact_candidate_limit,
            score=runtime.retrieval_vector_score_threshold,
        )
    candidate_lists = {
        "dense": dense_rows,
        "lexical": lexical_rows,
        "fact": fact_rows,
        "graph": graph_rows,
    }
    deterministic_boosts = _deterministic_ranking_boosts(semantic_query, candidate_lists)
    ranking_result = rank_candidate_lists(
        semantic_query,
        candidate_lists,
        source_weights={
            "dense": runtime.retrieval_dense_candidate_weight,
            "lexical": runtime.retrieval_lexical_candidate_weight,
            "fact": runtime.retrieval_fact_candidate_weight,
            "graph": runtime.retrieval_graph_weight,
        },
        fusion_k=runtime.retrieval_rank_fusion_k,
        exact_terms=query_plan.exact_terms,
        reranker=runtime.semantic_reranker,
        reranker_timeout_seconds=runtime.reranker_timeout_seconds,
        reranker_candidate_limit=runtime.reranker_candidate_limit,
        projection_text_limit=runtime.reranker_projection_text_limit,
        deterministic_boosts=deterministic_boosts,
    )
    grouped = group_conversation_results(ranking_result.rows)
    payload: dict[str, Any] = {
        "status": "ok",
        "results": _apply_result_mode(grouped, result_mode)[:top_k],
    }
    if (
        filters.has_filters
        or status_filter != _MEMORY_STATUS_ACTIVE
        or vector_filter_diagnostics["attempts"] > 1
    ):
        payload["diagnostics"] = {"vector_filtering": vector_filter_diagnostics}
    if graph_diagnostics["enabled"] and graph_diagnostics["candidate_count"]:
        payload.setdefault("diagnostics", {})["graph"] = graph_diagnostics
    if include_query_plan or runtime.semantic_reranker is not None:
        payload.setdefault("diagnostics", {})["ranking"] = ranking_result.diagnostics
    if include_query_plan:
        payload.setdefault("diagnostics", {})["query_plan"] = query_plan.diagnostics()
    _record_audit_event(
        "memory.searched",
        owner_id=owner_id,
        project_id=effective_project_id,
        metadata={
            "query_hash": _audit_hash(query),
            "top_k": top_k,
            "result_count": len(payload["results"]),
            "result_mode": result_mode,
            "memory_status": status_filter,
            "filters": {
                "source": bool(filters.source),
                "date_from": bool(filters.date_from),
                "date_to": bool(filters.date_to),
                "tags": len(filters.tags),
                "thread_id": bool(filters.thread_id),
                "source_client": bool(filters.source_client),
                "source_session_id": bool(filters.source_session_id),
            },
        },
    )
    return payload


def _adaptive_candidate_limit(
    *,
    configured_limit: int,
    top_k: int,
    candidate_multiplier: int,
    preserve_configured_limit: bool,
) -> int:
    hard_limit = max(1, int(configured_limit))
    if preserve_configured_limit:
        return hard_limit
    requested_results = max(1, int(top_k))
    multiplier = max(1, int(candidate_multiplier))
    return min(hard_limit, requested_results * multiplier)


def _vector_search_filters(
    *,
    owner_id: str | None,
    requested_project_id: str | None,
    effective_project_id: str,
    memory_status: str,
    filters: ConversationFilters,
) -> VectorSearchFilters:
    equalities: dict[str, str] = {
        "project_id": effective_project_id,
        "memory_status": memory_status,
    }
    if owner_id is not None and requested_project_id is None:
        equalities["owner_id"] = owner_id
    if filters.source:
        equalities["source"] = filters.source
    if filters.thread_id:
        equalities["thread_id"] = filters.thread_id
    if filters.source_client:
        equalities["source_client"] = filters.source_client
    if filters.source_session_id:
        equalities["source_session_id"] = filters.source_session_id
    ranges = {}
    if filters.date_from or filters.date_to:
        ranges["timestamp"] = VectorDateRange(
            from_value=filters.date_from,
            to_value=filters.date_to,
        )
    return VectorSearchFilters(
        equals=equalities,
        any_of={"tags": filters.tags} if filters.tags else {},
        booleans={"handoff": True} if filters.handoff_only else {},
        date_ranges=ranges,
    )


def _filtered_vector_candidates(
    *,
    runtime: RuntimeDependencies,
    query_vector: list[float],
    top_k: int,
    candidate_multiplier: int,
    owner_id: str | None,
    project_id: str,
    memory_status: str,
    conversation_filters: ConversationFilters,
    vector_filters: VectorSearchFilters,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    supported_fields = _vector_filter_fields(runtime.vector_store)
    pushed = vector_filters.only(supported_fields)
    residual = vector_filters.without(supported_fields)
    candidate_k = max(top_k, top_k * candidate_multiplier)
    if not residual.is_empty:
        candidate_k = min(candidate_k, _MAX_FILTER_FALLBACK_CANDIDATES)

    attempts = 0
    matches: list[dict[str, Any]] = []
    while True:
        attempts += 1
        search_kwargs: dict[str, Any] = {"top_k": candidate_k}
        if not pushed.is_empty:
            search_kwargs["filters"] = pushed
        matches = runtime.vector_store.search(query_vector, **search_kwargs)
        if residual.is_empty or _matching_vector_candidate_count(
            matches,
            metadata_store=runtime.metadata_store,
            owner_id=owner_id,
            project_id=project_id,
            memory_status=memory_status,
            filters=conversation_filters,
        ) >= top_k:
            break
        if len(matches) < candidate_k or candidate_k >= _MAX_FILTER_FALLBACK_CANDIDATES:
            break
        candidate_k = min(candidate_k * 2, _MAX_FILTER_FALLBACK_CANDIDATES)

    diagnostics = {
        "supported_fields": sorted(supported_fields),
        "pushed_fields": sorted(pushed.fields),
        "residual_fields": sorted(residual.fields),
        "fallback_active": not residual.is_empty,
        "candidate_limit": candidate_k,
        "attempts": attempts,
    }
    return matches, diagnostics


def _vector_filter_fields(vector_store: Any) -> frozenset[str]:
    capabilities = getattr(vector_store, "capabilities", None)
    if not callable(capabilities):
        return frozenset()
    reported = capabilities()
    if not bool(getattr(reported, "supports_vector_filtering", False)):
        return frozenset()
    return frozenset(str(field) for field in getattr(reported, "vector_filter_fields", ()))


def _matching_vector_candidate_count(
    matches: Sequence[Mapping[str, Any]],
    *,
    metadata_store: Any,
    owner_id: str | None,
    project_id: str,
    memory_status: str,
    filters: ConversationFilters,
) -> int:
    ids = _unique_strings([str(match["memory_id"]) for match in matches])
    conversations = metadata_store.get_many(ids)
    return sum(
        1
        for match in matches
        if _conversation_visible(
            conversations.get(str(match["memory_id"])),
            owner_id,
            project_id,
            memory_status,
        )
        and _conversation_matches_filters(
            conversations.get(str(match["memory_id"])),
            filters,
        )
    )


def _validate_result_mode(result_mode: str) -> None:
    if result_mode not in _RESULT_MODES:
        raise ValueError(result_mode_error_message())


def _apply_result_mode(rows: list[dict[str, Any]], result_mode: str) -> list[dict[str, Any]]:
    if result_mode in {SearchResultMode.CHUNKS, SearchResultMode.HANDOFF}:
        return rows
    if result_mode == SearchResultMode.THREADS:
        return _thread_result_rows(rows)
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for row in rows:
        memory_id = str(row.get("id", ""))
        if memory_id not in grouped:
            grouped[memory_id] = []
            order.append(memory_id)
        grouped[memory_id].append(row)

    compacted: list[dict[str, Any]] = []
    for memory_id in order:
        chunk_rows = grouped[memory_id]
        best = dict(chunk_rows[0])
        evidence = [_citation_from_row(row) for row in chunk_rows]
        best["matching_chunks"] = len(chunk_rows)
        best["evidence_chunks"] = evidence
        best["used_in_answer"] = False
        if result_mode == SearchResultMode.CONVERSATIONS:
            best["chunk_index"] = 0
            best["role"] = ""
            best["text"] = _conversation_result_text(best.get("conversation"), evidence)
        compacted.append(best)
    return compacted


def _thread_result_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for row in rows:
        thread_id = _thread_id_from_conversation(row.get("conversation"))
        if thread_id not in grouped:
            grouped[thread_id] = []
            order.append(thread_id)
        grouped[thread_id].append(row)

    thread_rows: list[dict[str, Any]] = []
    for thread_id in order:
        thread_matches = grouped[thread_id]
        best = dict(thread_matches[0])
        conversation_ids = _unique_strings(
            [str(row.get("id", "")) for row in thread_matches if row.get("id")]
        )
        best[ThreadResultKey.THREAD_ID] = thread_id
        best[ThreadResultKey.THREAD_CONVERSATION_IDS] = conversation_ids
        best[ThreadResultKey.THREAD_CONVERSATION_COUNT] = len(conversation_ids)
        best[ThreadResultKey.MATCHING_CONVERSATIONS] = len(conversation_ids)
        best[ThreadResultKey.MATCHING_CHUNKS] = sum(
            int(row.get("matching_chunks", 1)) for row in thread_matches
        )
        best[ThreadResultKey.EVIDENCE_CHUNKS] = [_citation_from_row(row) for row in thread_matches]
        best[ThreadResultKey.USED_IN_ANSWER] = False
        best["chunk_index"] = 0
        best["role"] = ""
        best["text"] = _thread_result_text(thread_id, conversation_ids, thread_matches)
        return_row = _strip_internal_ranking_fields(best)
        thread_rows.append(return_row)
    return thread_rows


def _thread_id_from_conversation(conversation: Any) -> str:
    if not isinstance(conversation, dict):
        return "thread:unknown"
    metadata = conversation.get("metadata")
    if isinstance(metadata, dict) and metadata.get(ThreadMetadataKey.THREAD_ID):
        return str(metadata[ThreadMetadataKey.THREAD_ID])
    return f"conversation:{conversation.get('id', 'unknown')}"


def _thread_result_text(
    thread_id: str, conversation_ids: list[str], thread_matches: list[dict[str, Any]]
) -> str:
    return (
        f"{thread_id}: {len(conversation_ids)} conversation(s), "
        f"{len(thread_matches)} matching chunk(s)"
    )


def _strip_internal_ranking_fields(row: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(row)
    cleaned.pop("_grouped_score", None)
    cleaned.pop("_original_rank", None)
    cleaned.pop("_ranking_score", None)
    cleaned.pop("_ranking_position", None)
    cleaned.pop("_ranking_boost", None)
    cleaned.pop("_graph_boost", None)
    cleaned.pop("_graph_relationship_id", None)
    cleaned.pop("_graph_predicate", None)
    return cleaned


def _conversation_result_text(conversation: Any, evidence: list[dict[str, Any]]) -> str:
    if isinstance(conversation, dict):
        title = str(
            conversation.get("title") or conversation.get("source") or conversation.get("id")
        )
        return f"{title}: {len(evidence)} matching chunk(s)"
    return f"{len(evidence)} matching chunk(s)"


def group_conversation_results(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    group_scores: dict[str, float] = {}
    group_counts: dict[str, int] = {}
    group_positions: dict[str, int] = {}
    for row in rows:
        memory_id = str(row.get("id", ""))
        if not memory_id:
            continue
        score = float(row.get("_ranking_score", row.get("score", 0.0)))
        group_scores[memory_id] = min(score, group_scores.get(memory_id, score))
        group_counts[memory_id] = group_counts.get(memory_id, 0) + 1
        position = row.get("_ranking_position")
        if isinstance(position, int):
            group_positions[memory_id] = min(
                position, group_positions.get(memory_id, position)
            )

    enriched: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        memory_id = str(row.get("id", ""))
        row_score = float(row.get("_ranking_score", row.get("score", 0.0)))
        conversation_score = group_scores.get(memory_id, row_score)
        grouped_score = row_score
        ranking_position = row.get("_ranking_position")
        position_is_nearby = (
            isinstance(ranking_position, int)
            and memory_id in group_positions
            and ranking_position - group_positions[memory_id] <= 2
        )
        if position_is_nearby or (
            ranking_position is None
            and row_score - conversation_score <= _CONVERSATION_GROUP_SCORE_WINDOW
        ):
            grouped_score = conversation_score
        enriched_row = dict(row)
        enriched_row["conversation_score"] = conversation_score
        enriched_row["conversation_match_count"] = group_counts.get(memory_id, 1)
        enriched_row["_original_rank"] = index
        enriched_row["_grouped_score"] = grouped_score
        enriched.append(enriched_row)

    grouped = sorted(
        enriched,
        key=lambda row: (
            float(row["_grouped_score"]),
            -float(row.get("_ranking_boost", 0.0)),
            str(row.get("id", "")),
            (
                float(row.get("score", 0.0))
                if row.get("_ranking_position") is None
                else 0.0
            ),
            int(row.get("chunk_index", 0)),
            int(row["_original_rank"]),
        ),
    )
    for row in grouped:
        row.pop("_grouped_score", None)
        row.pop("_original_rank", None)
        row.pop("_ranking_score", None)
        row.pop("_ranking_position", None)
        row.pop("_ranking_boost", None)
        row.pop("_graph_boost", None)
        row.pop("_graph_relationship_id", None)
        row.pop("_graph_predicate", None)
        row.pop("_fusion_score", None)
        row.pop("_candidate_sources", None)
        row.pop("_exact_priority", None)
        row.pop("_reranker_score", None)
        row.pop("_deterministic_boost", None)
        row.pop("_fact_id", None)
    return grouped


def _keyword_conversations(
    metadata_store: Any,
    query: str,
    *,
    enabled: bool,
    limit: int,
    owner_id: str | None = None,
    project_id: str | None = None,
    memory_status: str = _MEMORY_STATUS_ACTIVE,
    filters: ConversationFilters | None = None,
) -> list[dict[str, Any]]:
    if not enabled:
        return []
    status_filter = _validate_memory_status_filter(memory_status)
    filters = filters or ConversationFilters()
    if hasattr(metadata_store, "search_text"):
        try:
            candidates = metadata_store.search_text(query, limit=limit, project_id=project_id)
        except TypeError:
            candidates = metadata_store.search_text(query, limit=limit)
        matches = [
            item
            for item in candidates
            if isinstance(item, dict)
            and _conversation_visible(item, owner_id, project_id, status_filter)
            and _conversation_matches_filters(item, filters)
        ]
        query_tokens = _query_tokens(query)
        if matches or len(query_tokens) < 2:
            return matches

        expanded: dict[str, dict[str, Any]] = {}
        for token in query_tokens:
            try:
                token_candidates = metadata_store.search_text(
                    token, limit=limit, project_id=project_id
                )
            except TypeError:
                token_candidates = metadata_store.search_text(token, limit=limit)
            for item in token_candidates:
                if (
                    isinstance(item, dict)
                    and _conversation_visible(item, owner_id, project_id, status_filter)
                    and _conversation_matches_filters(item, filters)
                ):
                    expanded[str(item.get("id", ""))] = item
        return sorted(
            expanded.values(),
            key=lambda item: (
                -sum(
                    token in _conversation_search_text(item).casefold()
                    for token in query_tokens
                ),
                str(item.get("id", "")),
            ),
        )[:limit]
    rows = getattr(metadata_store, "by_id", None) or getattr(metadata_store, "rows", None)
    if not isinstance(rows, dict):
        return []
    tokens = _query_tokens(query)
    if not tokens:
        return []
    matches: list[dict[str, Any]] = []
    for conversation in rows.values():
        if not isinstance(conversation, dict):
            continue
        if not _conversation_visible(conversation, owner_id, project_id, status_filter):
            continue
        if not _conversation_matches_filters(conversation, filters):
            continue
        text = _conversation_search_text(conversation).lower()
        if all(token in text for token in tokens):
            matches.append(conversation)
    return matches[:limit]


def _fact_candidate_rows(
    query: str,
    *,
    owner_id: str | None,
    project_id: str,
    memory_status: str,
    filters: ConversationFilters,
    limit: int,
    score: float,
) -> list[dict[str, Any]]:
    facts = fact_search(
        query=query,
        owner_id=owner_id,
        project_id=project_id,
        source=filters.source,
        date_from=filters.date_from,
        date_to=filters.date_to,
    ).get("results", [])
    rows: list[dict[str, Any]] = []
    source_conversations = _source_conversations_for_facts(facts)
    seen: set[tuple[str, int]] = set()
    for fact in facts:
        if not isinstance(fact, dict):
            continue
        memory_id = str(fact.get(FactField.SOURCE_CONVERSATION_ID.value, ""))
        if not memory_id:
            continue
        conversation = _with_generated_summary_metadata(source_conversations.get(memory_id))
        if not _conversation_visible(conversation, owner_id, project_id, memory_status):
            continue
        if not _conversation_matches_filters(conversation, filters):
            continue
        messages = conversation.get("messages", []) if isinstance(conversation, dict) else []
        if not isinstance(messages, list) or not messages:
            continue
        source_indexes = fact.get(FactField.SOURCE_MESSAGE_INDEXES.value, [])
        allowed_indexes = [
            int(index)
            for index in source_indexes
            if isinstance(index, int) and 0 <= index < len(messages)
        ] if isinstance(source_indexes, list) else []
        candidate_indexes = allowed_indexes or list(range(len(messages)))
        query_tokens = set(_query_tokens(query, limit=None))
        chunk_index = min(
            candidate_indexes,
            key=lambda index: (
                -len(
                    query_tokens.intersection(
                        _query_tokens(str(messages[index].get("text", "")), limit=None)
                    )
                )
                if isinstance(messages[index], dict)
                else 0,
                index,
            ),
        )
        message = messages[chunk_index]
        if not isinstance(message, dict) or (memory_id, chunk_index) in seen:
            continue
        seen.add((memory_id, chunk_index))
        rows.append(
            {
                "id": memory_id,
                "score": float(score),
                "chunk_index": chunk_index,
                "role": str(message.get("role", "")),
                "text": str(message.get("text", "")),
                "conversation": conversation,
                "_fact_id": fact.get(FactField.ID.value),
            }
        )
        if len(rows) >= limit:
            break
    return rows


def _graph_candidate_rows(
    *,
    query: str,
    owner_id: str | None,
    project_id: str | None,
    existing_keys: set[tuple[str, int, str]],
    score: float,
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    runtime = _runtime()
    diagnostics = {
        "enabled": bool(runtime.retrieval_graph_enabled),
        "quality_gate_passed": bool(runtime.retrieval_graph_quality_gate_passed),
        "candidate_count": 0,
        "influenced_ids": [],
    }
    if not runtime.retrieval_graph_enabled or not runtime.retrieval_graph_quality_gate_passed:
        return [], diagnostics
    relationships = graph_relationship_search(owner_id=owner_id, project_id=project_id)["results"]
    query_tokens = set(_query_tokens(query))
    scored: list[tuple[int, dict[str, Any]]] = []
    for relationship in relationships:
        overlap = len(query_tokens & set(_query_tokens(_relationship_search_text(relationship))))
        if overlap > 0:
            scored.append((overlap, relationship))
    scored.sort(key=lambda item: (-item[0], str(item[1].get("id", ""))))
    rows: list[dict[str, Any]] = []
    influenced_ids: list[str] = []
    for _, relationship in scored[:limit]:
        conversation_id = _relationship_conversation_id(relationship)
        if not conversation_id:
            continue
        conversation = retrieve(conversation_id, owner_id=owner_id, project_id=project_id)
        if not isinstance(conversation, dict):
            continue
        row = _keyword_result_row(conversation, score=score, query=query)
        row["_graph_boost"] = float(runtime.retrieval_graph_weight)
        row["_graph_relationship_id"] = relationship.get("id")
        row["_graph_predicate"] = relationship.get("predicate")
        key = (str(row["id"]), int(row["chunk_index"]), str(row["text"]))
        if key in existing_keys:
            continue
        rows.append(row)
        existing_keys.add(key)
        influenced_ids.append(str(row["id"]))
    diagnostics["candidate_count"] = len(rows)
    diagnostics["influenced_ids"] = influenced_ids
    return rows, diagnostics


def _relationship_search_text(relationship: dict[str, Any]) -> str:
    return " ".join(
        [
            str(relationship.get("subject", "")),
            str(relationship.get("predicate", "")),
            str(relationship.get("object", "")),
        ]
    )


def _relationship_conversation_id(relationship: dict[str, Any]) -> str | None:
    provenance = relationship.get("provenance")
    if not isinstance(provenance, list) or not provenance:
        return None
    first = provenance[0]
    if not isinstance(first, dict):
        return None
    conversation_id = first.get("conversation_id")
    return str(conversation_id) if conversation_id else None


def _passes_retrieval_threshold(*, query: str, row: dict[str, Any], threshold: float) -> bool:
    score = float(row.get("score", 0.0))
    if score <= threshold:
        return True
    return _chunk_keyword_overlap(query, row) > 0


def _deterministic_ranking_boosts(
    query: str,
    candidate_lists: Mapping[str, Sequence[dict[str, Any]]],
) -> dict[str, float]:
    boosts: dict[str, float] = {}
    keyword_enabled = _runtime().retrieval_keyword_enabled
    for rows in candidate_lists.values():
        for row in rows:
            key = f"{row.get('id', '')}:{int(row.get('chunk_index', 0))}"
            chunk_signal = (
                float(min(_chunk_keyword_overlap(query, row), 3)) if keyword_enabled else 0.0
            )
            boost = chunk_signal + _advanced_scoring_boost(row)
            boosts[key] = max(boosts.get(key, 0.0), boost)
    return boosts


def _advanced_scoring_boost(row: dict[str, Any]) -> float:
    runtime = _runtime()
    if not runtime.retrieval_advanced_scoring_enabled:
        return 0.0
    conversation = row.get("conversation")
    if not isinstance(conversation, dict):
        return 0.0
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        return 0.0
    raw = metadata.get("advanced_memory")
    if not isinstance(raw, dict):
        return 0.0
    try:
        signals = MemoryScoringSignals.model_validate(raw)
    except ValueError:
        return 0.0
    scoring = advanced_relevance_boost(
        signals,
        MemoryScoringWeights(
            recency_weight=runtime.retrieval_recency_weight,
            importance_weight=runtime.retrieval_importance_weight,
            pin_weight=runtime.retrieval_pin_weight,
            access_weight=runtime.retrieval_access_weight,
        ),
    )
    row["ranking_explanation"] = {"advanced_memory": scoring["signals"]}
    return float(scoring["boost"])


def _keyword_result_row(
    conversation: dict[str, Any], *, score: float, query: str | None = None
) -> dict[str, Any]:
    messages = conversation.get("messages", [])
    message_rows = messages if isinstance(messages, list) else []
    indexed_messages = [
        (index, message)
        for index, message in enumerate(message_rows)
        if isinstance(message, dict)
    ]
    if query and indexed_messages:
        query_tokens = set(_query_tokens(query, limit=None))
        chunk_index, first_message = min(
            indexed_messages,
            key=lambda item: (
                -len(query_tokens.intersection(_query_tokens(str(item[1].get("text", "")), limit=None))),
                item[0],
            ),
        )
    elif indexed_messages:
        chunk_index, first_message = indexed_messages[0]
    else:
        chunk_index, first_message = 0, {}
    return {
        "id": str(conversation["id"]),
        "score": float(score),
        "chunk_index": chunk_index,
        "role": str(first_message.get("role", "")),
        "text": str(first_message.get("text", "")),
        "conversation": conversation,
    }


def _chunk_keyword_overlap(query: str, row: Mapping[str, Any]) -> int:
    tokens = set(_query_tokens(query))
    if not tokens:
        return 0
    text_tokens = set(_query_tokens(str(row.get("text", "")), limit=None))
    return len(tokens.intersection(text_tokens))


def _conversation_search_text(conversation: dict[str, Any]) -> str:
    return _conversation_search_text_with_cache(conversation, cache=None)


def _conversation_search_text_with_cache(
    conversation: dict[str, Any], *, cache: dict[int, str] | None
) -> str:
    cache_key = id(conversation)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    parts = [
        str(conversation.get("id", "")),
        str(conversation.get("source", "")),
        str(conversation.get("title", "")),
    ]
    messages = conversation.get("messages", [])
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict):
                parts.append(str(message.get("role", "")))
                parts.append(str(message.get("text", "")))
    metadata = conversation.get("metadata", {})
    if isinstance(metadata, dict):
        parts.extend(_metadata_search_values(metadata))
    search_text = " ".join(parts)
    if cache is not None:
        cache[cache_key] = search_text
    return search_text


def _metadata_search_values(metadata: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("tags", "auto_tags", "tag_sources", "topics", "summary", "generated_summary"):
        value = metadata.get(key)
        if isinstance(value, list):
            values.extend(str(item) for item in value)
        elif isinstance(value, dict):
            for item in value.values():
                if isinstance(item, list):
                    values.extend(str(child) for child in item)
                elif item is not None:
                    values.append(str(item))
        elif value is not None:
            values.append(str(value))
    return values


def _query_tokens(query: str, *, limit: int | None = 8) -> list[str]:
    tokens = [
        token.lower()
        for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]*", query)
        if len(token) >= 2
    ]
    return tokens[:limit] if limit is not None else tokens


def _unique_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            output.append(value)
    return output


def retrieve(
    memory_id: str,
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
    memory_status: str = _MEMORY_STATUS_ACTIVE,
) -> dict[str, Any] | None:
    runtime = _runtime()
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_READER
    )
    status_filter = _validate_memory_status_filter(memory_status)
    conversation = runtime.metadata_store.get(memory_id)
    if not _conversation_visible(conversation, owner_id, effective_project_id, status_filter):
        _record_audit_event(
            "memory.retrieved",
            owner_id=owner_id,
            project_id=effective_project_id,
            memory_id=memory_id,
            outcome="not_found",
            reason_code="not_visible",
            metadata={"memory_status": status_filter},
        )
        return None
    conversation = _repair_retrieved_index_chunks(memory_id, conversation)
    result = _with_generated_summary_metadata(conversation)
    if result is not None:
        result = dict(result)
        result["lineage"] = _lineage_view(
            result,
            owner_id=owner_id,
            project_id=effective_project_id,
        )
    _record_audit_event(
        "memory.retrieved",
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_id=memory_id,
        metadata={"memory_status": status_filter},
    )
    return result


def ask(
    question: str,
    top_k: int = 5,
    max_context_tokens: int | None = None,
    result_mode: str = SearchResultMode.CHUNKS.value,
    owner_id: str | None = None,
    project_id: str | None = None,
    memory_status: str = _MEMORY_STATUS_ACTIVE,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    tags: Sequence[str] | None = None,
    thread_id: str | None = None,
    handoff_only: bool = False,
    source_client: str | None = None,
    source_session_id: str | None = None,
    include_query_plan: bool = False,
    _now: datetime | None = None,
) -> dict[str, Any]:
    _validate_result_mode(result_mode)
    runtime = _runtime()
    query_plan = plan_retrieval_query(
        question,
        explicit_filters={
            "source": source,
            "date_from": date_from,
            "date_to": date_to,
            "tags": tags,
            "thread_id": thread_id,
            "handoff_only": handoff_only,
            "source_client": source_client,
            "source_session_id": source_session_id,
        },
        planner=runtime.query_planner,
        planner_timeout_seconds=runtime.query_planner_timeout_seconds,
        now=_now,
    )
    filters = ConversationFilters.from_options(**query_plan.filters.model_dump())
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_READER
    )
    status_filter = _validate_memory_status_filter(memory_status)
    fact_answer = (
        None
        if result_mode == SearchResultMode.HANDOFF
        or query_plan.intent == RetrievalIntent.HISTORICAL_USER_QUESTIONS
        else _answer_from_facts(
            question,
            top_k=top_k,
            result_mode=result_mode,
            owner_id=owner_id,
            project_id=effective_project_id,
            filters=filters,
            include_context=False,
        )
    )
    if (
        fact_answer is not None
        and status_filter == _MEMORY_STATUS_ACTIVE
        and _fact_answer_fast_path(fact_answer, question=question)
    ):
        _record_audit_event(
            "memory.asked",
            owner_id=owner_id,
            project_id=effective_project_id,
            metadata={
                "question_hash": _audit_hash(question),
                "top_k": top_k,
                "result_count": len(fact_answer.get("results", [])),
                "answer_basis": fact_answer.get("answer_basis"),
                "memory_status": status_filter,
            },
        )
        return _with_query_plan_diagnostics(
            fact_answer, query_plan=query_plan, include=include_query_plan
        )

    retrieval_result_mode = (
        SearchResultMode.CHUNKS.value
        if result_mode == SearchResultMode.HANDOFF
        else result_mode
    )
    search_result = _search_for_ask(
        question=question,
        top_k=top_k,
        result_mode=retrieval_result_mode,
        owner_id=owner_id,
        project_id=effective_project_id,
        memory_status=status_filter,
        filters=filters,
        query_plan=query_plan,
    )
    matches = search_result.get("results", [])
    if query_plan.intent == RetrievalIntent.HISTORICAL_USER_QUESTIONS:
        result = _historical_user_questions_result(matches, top_k=top_k)
        _record_audit_event(
            "memory.asked",
            owner_id=owner_id,
            project_id=effective_project_id,
            outcome="ok" if result["citations"] else "not_found",
            metadata={
                "question_hash": _audit_hash(question),
                "top_k": top_k,
                "result_count": len(result["results"]),
                "answer_basis": result["answer_basis"],
                "memory_status": status_filter,
            },
        )
        return _with_query_plan_diagnostics(
            result, query_plan=query_plan, include=include_query_plan
        )
    if result_mode == SearchResultMode.HANDOFF:
        token_budget = (
            max_context_tokens
            if max_context_tokens is not None
            else min(runtime.ask_max_context_tokens, _DEFAULT_HANDOFF_CONTEXT_TOKENS)
        )
        result = _handoff_ask_result(
            question=question,
            matches=matches[:top_k],
            project_id=effective_project_id,
            thread_id=filters.thread_id,
            token_budget=token_budget,
            encoding=runtime.tokenizer_encoding,
        )
        _record_audit_event(
            "memory.asked",
            owner_id=owner_id,
            project_id=effective_project_id,
            metadata={
                "question_hash": _audit_hash(question),
                "top_k": top_k,
                "result_count": len(result.get("results", [])),
                "answer_basis": "handoff",
                "memory_status": status_filter,
            },
        )
        return _with_query_plan_diagnostics(
            result, query_plan=query_plan, include=include_query_plan
        )
    if fact_answer is not None and status_filter == _MEMORY_STATUS_ACTIVE:
        result = _arbitrate_fact_and_chunk_evidence(
            fact_answer=fact_answer,
            matches=matches,
            question=question,
            top_k=top_k,
            max_context_tokens=max_context_tokens,
        )
        _record_audit_event(
            "memory.asked",
            owner_id=owner_id,
            project_id=effective_project_id,
            metadata={
                "question_hash": _audit_hash(question),
                "top_k": top_k,
                "result_count": len(result.get("results", [])),
                "answer_basis": result.get("answer_basis"),
                "memory_status": status_filter,
            },
        )
        return _with_query_plan_diagnostics(
            result, query_plan=query_plan, include=include_query_plan
        )
    if not matches:
        _record_audit_event(
            "memory.asked",
            owner_id=owner_id,
            project_id=effective_project_id,
            outcome="not_found",
            metadata={
                "question_hash": _audit_hash(question),
                "top_k": top_k,
                "result_count": 0,
                "answer_basis": _AskAnswerBasis.NOT_FOUND.value,
                "memory_status": status_filter,
            },
        )
        result = _enum_keyed_payload(
            {
                _AskResponseKey.STATUS: _AskResponseStatus.OK.value,
                _AskResponseKey.RESULTS: [],
                _AskResponseKey.ANSWER: "I could not find relevant memory for that question.",
                _AskResponseKey.CITATIONS: [],
                _AskResponseKey.CONFIDENCE: "none",
                _AskResponseKey.CONFIDENCE_REASON: "No matching memory or facts were found.",
                _AskResponseKey.ANSWER_BASIS: _AskAnswerBasis.NOT_FOUND.value,
                _AskResponseKey.PROVENANCE: [],
                _AskResponseKey.EVIDENCE: [],
                _AskResponseKey.STRUCTURED_EVIDENCE: _enum_keyed_payload(
                    {
                        _StructuredEvidenceKey.FACTS: [],
                        _StructuredEvidenceKey.RESULTS: [],
                    }
                ),
            }
        )
        return _with_query_plan_diagnostics(
            result, query_plan=query_plan, include=include_query_plan
        )

    budget_enabled = runtime.tokenizer_enabled or max_context_tokens is not None
    if not budget_enabled:
        result = _ask_from_matches(matches, top_k=top_k, question=question)
        _record_audit_event(
            "memory.asked",
            owner_id=owner_id,
            project_id=effective_project_id,
            metadata={
                "question_hash": _audit_hash(question),
                "top_k": top_k,
                "result_count": len(result.get("results", [])),
                "answer_basis": result.get("answer_basis"),
                "memory_status": status_filter,
            },
        )
        return _with_query_plan_diagnostics(
            result, query_plan=query_plan, include=include_query_plan
        )

    token_budget = (
        max_context_tokens if max_context_tokens is not None else runtime.ask_max_context_tokens
    )
    (
        selected_matches,
        citations,
        context_lines,
        tokens_used,
        chunks_dropped,
        context_truncated,
    ) = _select_ask_context(
        matches=matches[:top_k],
        max_context_tokens=token_budget,
        encoding=runtime.tokenizer_encoding,
    )
    result = _budgeted_direct_memory_ask_result(
        selected_matches=selected_matches,
        citations=citations,
        context_lines=context_lines,
        question=question,
        tokens_used=tokens_used,
        chunks_dropped=chunks_dropped,
        context_truncated=context_truncated,
        tokenizer_encoding=runtime.tokenizer_encoding,
    )
    _record_audit_event(
        "memory.asked",
        owner_id=owner_id,
        project_id=effective_project_id,
        metadata={
            "question_hash": _audit_hash(question),
            "top_k": top_k,
            "result_count": len(selected_matches),
            "answer_basis": result.get("answer_basis"),
            "memory_status": status_filter,
            "context_tokens_used": tokens_used,
            "chunks_dropped": chunks_dropped,
        },
    )
    return _with_query_plan_diagnostics(
        result, query_plan=query_plan, include=include_query_plan
    )


def _search_for_ask(
    question: str,
    *,
    top_k: int,
    result_mode: str,
    owner_id: str | None = None,
    project_id: str | None = None,
    memory_status: str = _MEMORY_STATUS_ACTIVE,
    filters: ConversationFilters | None = None,
    query_plan: RetrievalQueryPlan | None = None,
) -> dict[str, Any]:
    filters = filters or ConversationFilters()
    search_operation = _SEARCH_OVERRIDE.get() or search
    try:
        return search_operation(
            query=question,
            top_k=top_k,
            result_mode=result_mode,
            owner_id=owner_id,
            project_id=project_id,
            memory_status=memory_status,
            source=filters.source,
            date_from=filters.date_from,
            date_to=filters.date_to,
            tags=filters.tags,
            thread_id=filters.thread_id,
            handoff_only=filters.handoff_only,
            source_client=filters.source_client,
            source_session_id=filters.source_session_id,
            _query_plan=query_plan,
        )
    except TypeError:
        if result_mode != SearchResultMode.CHUNKS:
            raise
        return search_operation(query=question, top_k=top_k)


def _with_query_plan_diagnostics(
    payload: dict[str, Any], *, query_plan: RetrievalQueryPlan, include: bool
) -> dict[str, Any]:
    payload[_AskResponseKey.INTERPRETED_SCOPE.value] = {
        "source": query_plan.filters.source,
        "date_from": query_plan.filters.date_from,
        "date_to": query_plan.filters.date_to,
        "intent": query_plan.intent.value,
    }
    if include:
        payload.setdefault("diagnostics", {})["query_plan"] = query_plan.diagnostics()
    return payload


def _historical_user_questions_result(
    matches: Sequence[dict[str, Any]], *, top_k: int
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    selected_rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    bounded_limit = max(0, top_k)
    if bounded_limit == 0:
        matches = ()
    for row in matches:
        conversation = row.get("conversation")
        if not isinstance(conversation, dict):
            continue
        memory_id = str(conversation.get("id") or row.get("id") or "")
        timestamp = str(conversation.get("timestamp") or "")
        source = str(conversation.get("source") or "")
        thread_id = _thread_id_from_conversation(conversation)
        messages = conversation.get("messages")
        if not isinstance(messages, list):
            continue
        for chunk_index, message in enumerate(messages):
            if not isinstance(message, dict) or str(message.get("role", "")).casefold() != "user":
                continue
            text = redact_secrets(" ".join(str(message.get("text", "")).split()))
            if not text:
                continue
            text = _truncate_summary_text(text, limit=600)
            identity = (thread_id, text.casefold())
            if identity in seen:
                continue
            seen.add(identity)
            citation = {
                "id": memory_id,
                "chunk_index": chunk_index,
                "source": source,
                "timestamp": timestamp,
                "thread_id": thread_id,
            }
            item = {
                "date": timestamp[:10] if timestamp else None,
                "text": text,
                "citation": citation,
            }
            items.append(item)
            citations.append(citation)
            selected_rows.append(
                {
                    **row,
                    "id": memory_id,
                    "chunk_index": chunk_index,
                    "role": "user",
                    "text": text,
                }
            )
            if len(items) >= bounded_limit:
                break
        if len(items) >= bounded_limit:
            break

    found = bool(items)
    return _enum_keyed_payload(
        {
            _AskResponseKey.STATUS: _AskResponseStatus.OK.value,
            _AskResponseKey.RESULTS: selected_rows,
            _AskResponseKey.ANSWER: items,
            _AskResponseKey.CITATIONS: citations,
            _AskResponseKey.CONFIDENCE: "high" if found else "none",
            _AskResponseKey.CONFIDENCE_REASON: (
                "User-authored questions were selected from the exact interpreted scope."
                if found
                else "No user-authored questions matched the exact interpreted scope."
            ),
            _AskResponseKey.ANSWER_BASIS: (
                _AskAnswerBasis.DIRECT_MEMORY.value
                if found
                else _AskAnswerBasis.NOT_FOUND.value
            ),
            _AskResponseKey.PROVENANCE: _provenance_from_matches(
                selected_rows, citations
            ),
            _AskResponseKey.EVIDENCE: _chunk_evidence_from_matches(selected_rows),
            _AskResponseKey.STRUCTURED_EVIDENCE: _enum_keyed_payload(
                {
                    _StructuredEvidenceKey.FACTS: [],
                    _StructuredEvidenceKey.RESULTS: selected_rows,
                }
            ),
        }
    )


def _next_chunk_index(conversation: dict[str, Any], *, fallback_start_index: int) -> int:
    metadata = conversation.get("metadata", {})
    index_chunks = (
        metadata.get(MetadataField.INDEX_CHUNKS.value) if isinstance(metadata, dict) else None
    )
    if isinstance(index_chunks, list):
        indexes = [
            int(chunk.get(IndexChunkField.CHUNK_INDEX.value, -1))
            for chunk in index_chunks
            if isinstance(chunk, dict)
        ]
        if indexes:
            return max(indexes) + 1
    return fallback_start_index


def _extend_index_chunks(obj: dict[str, Any], chunks: list[dict[str, Any]]) -> None:
    metadata = obj.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        obj["metadata"] = metadata
    existing = metadata.get(MetadataField.INDEX_CHUNKS.value)
    if not isinstance(existing, list):
        existing = []
    metadata[MetadataField.INDEX_CHUNKS.value] = existing + [
        {
            IndexChunkField.CHUNK_ID.value: str(chunk[IndexChunkField.CHUNK_ID.value]),
            IndexChunkField.CHUNK_INDEX.value: int(chunk[IndexChunkField.CHUNK_INDEX.value]),
            IndexChunkField.MESSAGE_HASH.value: str(chunk[IndexChunkField.MESSAGE_HASH.value]),
            IndexChunkField.ROLE.value: str(chunk[IndexChunkField.ROLE.value]),
            IndexChunkField.TEXT.value: str(chunk[IndexChunkField.TEXT.value]),
            IndexChunkField.INDEX_STATE.value: str(
                chunk.get(IndexChunkField.INDEX_STATE.value, IndexState.PENDING.value)
            ),
        }
        for chunk in chunks
    ]


def _ask_from_matches(
    matches: list[dict[str, Any]], *, top_k: int, question: str
) -> dict[str, Any]:
    citations: list[dict[str, Any]] = []
    for row in matches:
        citation = _citation_from_row(row)
        citations.append(citation)

    selected = matches[:top_k]
    selected_citations = citations[:top_k]
    return _direct_memory_ask_result(
        selected_matches=selected,
        citations=selected_citations,
        answer=_direct_memory_answer_text(selected, question=question),
        confidence=_confidence_from_matches(selected),
        confidence_reason=_confidence_reason_from_matches(selected),
    )


_HANDOFF_SECTION_PREFIXES: tuple[tuple[str, str], ...] = (
    ("confirmed progress:", "confirmed_progress"),
    ("progress:", "confirmed_progress"),
    ("decision:", "decisions"),
    ("changed file:", "changed_files"),
    ("changed files:", "changed_files"),
    ("command:", "commands_run"),
    ("validation:", "validation"),
    ("validated:", "validation"),
    ("blocker:", "blockers"),
    ("blocked:", "blockers"),
    ("next step:", "next_steps"),
    ("next steps:", "next_steps"),
)

_DEFAULT_HANDOFF_CONTEXT_TOKENS = 512
_HANDOFF_STALE_AFTER_DAYS = 30


def _handoff_ask_result(
    *,
    question: str,
    matches: list[dict[str, Any]],
    project_id: str | None,
    thread_id: str | None,
    token_budget: int,
    encoding: str,
) -> dict[str, Any]:
    selected, raw_citations, _, tokens_used, dropped, truncated = _select_ask_context(
        matches=matches,
        max_context_tokens=token_budget,
        encoding=encoding,
    )
    citations = [
        HandoffCitation(
            memory_id=str(item.get("id")),
            chunk_index=int(item.get("chunk_index", 0)),
            score=float(item.get("score", 0.0)),
            text=redact_secrets(str(item.get("text", ""))),
        )
        for item in raw_citations
        if item.get("id") is not None and str(item.get("text", "")).strip()
    ]
    refs = [f"{item.memory_id}#{item.chunk_index}" for item in citations]
    summary: list[HandoffClaim] = []
    sections: dict[str, list[Any]] = {
        "confirmed_progress": [],
        "decisions": [],
        "changed_files": [],
        "commands_run": [],
        "validation": [],
        "blockers": [],
        "next_steps": [],
    }
    for row, citation in zip(selected, citations, strict=False):
        text = redact_secrets(" ".join(str(row.get("text", "")).split()))
        if not text:
            continue
        ref = f"{citation.memory_id}#{citation.chunk_index}"
        summary.append(HandoffClaim(text=text, citations=[ref]))
        _classify_handoff_claim(text, ref=ref, sections=sections)

    timestamps = [
        _parse_handoff_timestamp(str(conversation.get("timestamp")))
        for row in selected
        for conversation in [row.get("conversation")]
        if isinstance(conversation, dict) and conversation.get("timestamp")
    ]
    now = datetime.now(UTC)
    source_agent = next(
        (
            str(conversation.get("source"))
            for row in selected
            for conversation in [row.get("conversation")]
            if isinstance(conversation, dict) and conversation.get("source")
        ),
        None,
    )
    notes: list[str] = []
    if not citations:
        notes.append("No authorized matching memory was found.")
    if truncated or dropped:
        notes.append("The packet is incomplete because the context token budget was reached.")
    for label, key in (
        ("confirmed progress", "confirmed_progress"),
        ("decisions", "decisions"),
        ("changed files", "changed_files"),
        ("commands", "commands_run"),
        ("validation", "validation"),
        ("blockers", "blockers"),
        ("next steps", "next_steps"),
    ):
        if not sections[key]:
            notes.append(f"No explicit {label} were found in the retrieved evidence.")

    explicit_goal = next(
        (
            HandoffClaim(
                text=claim.text[claim.text.casefold().find("goal:") + len("goal:") :].strip(),
                citations=claim.citations,
            )
            for claim in summary
            if "goal:" in claim.text.casefold()
            and claim.text[claim.text.casefold().find("goal:") + len("goal:") :].strip()
        ),
        None,
    )
    goal = explicit_goal or HandoffClaim(
        text="Insufficient cited evidence to identify the objective.", citations=[]
    )
    status = HandoffStatus.BLOCKED if sections["blockers"] else HandoffStatus.ACTIVE
    status_text = " ".join(claim.text.casefold() for claim in summary)
    if "status: complete" in status_text:
        status = HandoffStatus.COMPLETE
    elif "status: waiting_for_review" in status_text or "status: waiting for review" in status_text:
        status = HandoffStatus.WAITING_FOR_REVIEW

    updated_at = max(timestamps) if timestamps else now
    stale = bool(timestamps) and (now - updated_at).days > _HANDOFF_STALE_AFTER_DAYS
    unsupported = not citations
    incomplete = bool(truncated or dropped or explicit_goal is None or not sections["next_steps"])
    evidence_state = (
        "unsupported"
        if unsupported
        else "stale"
        if stale
        else "incomplete"
        if incomplete
        else "current"
    )
    if stale:
        notes.append(
            f"The newest cited evidence is older than {_HANDOFF_STALE_AFTER_DAYS} days."
        )
    resume_hint = HandoffResumeHint(
        objective=explicit_goal,
        confirmed_progress=sections["confirmed_progress"],
        blocker=sections["blockers"][0] if sections["blockers"] else None,
        immediate_next_action=sections["next_steps"][0] if sections["next_steps"] else None,
        evidence_state=evidence_state,
        stale=stale,
        incomplete=incomplete,
        regeneration_hint=(
            "Regenerate with memory_ask(result_mode=\"handoff\") to use current authorized memory."
        ),
    )

    packet = HandoffPacket(
        handoff_id=str(
            uuid5(
                NAMESPACE_URL,
                "|".join([project_id or "", thread_id or "", question.strip(), *refs]),
            )
        ),
        project_id=project_id,
        thread_id=thread_id,
        source_agent=source_agent,
        goal=goal,
        status=status,
        summary=summary,
        decisions=sections["decisions"],
        changed_files=sections["changed_files"],
        commands_run=sections["commands_run"],
        validation=sections["validation"],
        blockers=sections["blockers"],
        next_steps=sections["next_steps"],
        citations=citations,
        created_at=min(timestamps) if timestamps else now,
        updated_at=updated_at,
        confidence=_confidence_from_context(selected, context_truncated=truncated),
        completeness_notes=notes,
        context_tokens_used=tokens_used,
        context_token_budget=token_budget,
        context_truncated=truncated,
        resume_hint=resume_hint,
    )
    lineage_source = next(
        (
            conversation
            for row in selected
            for conversation in [row.get("conversation")]
            if isinstance(conversation, dict)
        ),
        None,
    )
    return {
        "status": "ok",
        "results": [_redact_handoff_value(item) for item in selected],
        "answer": "Handoff packet generated from authorized memory.",
        "citations": [item.model_dump() for item in citations],
        "confidence": packet.confidence,
        "confidence_reason": "; ".join(notes) or "All explicit handoff sections were found.",
        "answer_basis": "handoff",
        "handoff": packet.model_dump(mode="json"),
        "lineage": (
            _lineage_view(
                lineage_source,
                owner_id=_owner_id_from_conversation(lineage_source),
                project_id=project_id or LOCAL_DEFAULT_PROJECT_ID,
            )
            if lineage_source is not None
            else {
                "ancestors": [],
                "max_depth": _MAX_LINEAGE_DEPTH,
                "truncated": False,
                "missing_history": False,
                "cycle_detected": False,
            }
        ),
    }


def _classify_handoff_claim(text: str, *, ref: str, sections: dict[str, list[Any]]) -> None:
    lowered = text.casefold()
    for prefix, section in _HANDOFF_SECTION_PREFIXES:
        position = lowered.find(prefix)
        if position < 0:
            continue
        value = text[position + len(prefix) :].strip(" -")
        if not value:
            return
        if section == "changed_files":
            for path in (item.strip() for item in value.split(",")):
                if path:
                    sections[section].append(
                        HandoffChangedFile(path=path, text=value, citations=[ref])
                    )
        elif section == "commands_run":
            sections[section].append(HandoffCommand(command=value, text=value, citations=[ref]))
        else:
            sections[section].append(HandoffClaim(text=value, citations=[ref]))
        return


def _parse_handoff_timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _redact_handoff_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {key: _redact_handoff_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_handoff_value(item) for item in value]
    return value


def _budgeted_direct_memory_ask_result(
    *,
    selected_matches: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    context_lines: list[str],
    question: str,
    tokens_used: int,
    chunks_dropped: int,
    context_truncated: bool,
    tokenizer_encoding: str,
) -> dict[str, Any]:
    answer = (
        _direct_memory_answer_text(selected_matches, question=question)
        if context_lines
        else "I could not fit relevant memory within the context budget."
    )
    return _direct_memory_ask_result(
        selected_matches=selected_matches,
        citations=citations,
        answer=answer,
        confidence=_confidence_from_context(
            selected_matches,
            context_truncated=context_truncated,
        ),
        confidence_reason=_confidence_reason_from_matches(
            selected_matches,
            context_truncated=context_truncated,
        ),
        extra_fields={
            _AskResponseKey.CONTEXT_TOKENS_USED: tokens_used,
            _AskResponseKey.CHUNKS_SELECTED: len(selected_matches),
            _AskResponseKey.CHUNKS_DROPPED: chunks_dropped,
            _AskResponseKey.CONTEXT_TRUNCATED: context_truncated,
            _AskResponseKey.TOKENIZER_USED: tokenizer_used(tokenizer_encoding),
        },
    )


def _direct_memory_ask_result(
    *,
    selected_matches: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    answer: str,
    confidence: str,
    confidence_reason: str,
    extra_fields: dict[_AskResponseKey, Any] | None = None,
) -> dict[str, Any]:
    result = {
        _AskResponseKey.STATUS: _AskResponseStatus.OK.value,
        _AskResponseKey.RESULTS: selected_matches,
        _AskResponseKey.ANSWER: answer,
        _AskResponseKey.CITATIONS: citations,
        _AskResponseKey.CONFIDENCE: confidence,
        _AskResponseKey.CONFIDENCE_REASON: confidence_reason,
        _AskResponseKey.ANSWER_BASIS: _AskAnswerBasis.DIRECT_MEMORY.value,
        _AskResponseKey.PROVENANCE: _provenance_from_matches(
            selected_matches,
            citations,
        ),
        _AskResponseKey.EVIDENCE: _chunk_evidence_from_matches(selected_matches),
        _AskResponseKey.STRUCTURED_EVIDENCE: _enum_keyed_payload(
            {
                _StructuredEvidenceKey.FACTS: [],
                _StructuredEvidenceKey.RESULTS: selected_matches,
            }
        ),
    }
    if extra_fields:
        result.update(extra_fields)
    return _enum_keyed_payload(result)


def _direct_memory_answer_text(
    matches: Sequence[dict[str, Any]], *, question: str | None = None
) -> str:
    snippets = [
        snippet for row in matches for snippet in (_direct_memory_answer_snippet(row),) if snippet
    ]
    for snippet in snippets:
        if not _direct_memory_answer_snippet_is_question_echo(snippet, question):
            return snippet
    if snippets:
        return snippets[0]
    return "I found relevant memory, but it did not include usable text."


def _direct_memory_answer_snippet(row: dict[str, Any]) -> str:
    text = " ".join(str(row.get("text", "")).strip().split())
    if not text:
        return ""
    return _truncate_summary_text(text, limit=600)


def _direct_memory_answer_snippet_is_question_echo(snippet: str, question: str | None) -> bool:
    normalized_snippet = _normalized_question_echo_text(snippet)
    if question is not None and normalized_snippet == _normalized_question_echo_text(question):
        return True
    return snippet.rstrip().endswith("?")


def _normalized_question_echo_text(value: str) -> str:
    return " ".join(_query_tokens(value, limit=None))


def _enum_keyed_payload(payload: Mapping[_PayloadKey, Any]) -> dict[str, Any]:
    return {key.value: value for key, value in payload.items()}


def _fact_correction_qualifiers(
    correction: _FactCorrectionMatch,
) -> dict[str, str]:
    return _enum_keyed_payload(
        {
            _FactQualifierKey.ITEM: correction.item,
            _FactQualifierKey.CORRECTS: correction.old_value,
        }
    )


def _citation_from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "chunk_index": int(row.get("chunk_index", 0)),
        "score": float(row.get("score", 0.0)),
        "text": row.get("text", ""),
    }


def _select_ask_context(
    *,
    matches: list[dict[str, Any]],
    max_context_tokens: int,
    encoding: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], int, int, bool]:
    selected_matches: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    context_lines: list[str] = []
    tokens_used = 0
    chunks_dropped = 0
    context_truncated = False
    identity_cache: dict[
        tuple[str, int], tuple[str, int, str, int | None] | None
    ] = {}

    for row in matches:
        citation_id = row.get("id")
        chunk_index = int(row.get("chunk_index", 0))
        prefix = f"- [{citation_id}#{chunk_index}] "
        prefix_tokens = count_tokens(prefix, encoding)
        remaining = max_context_tokens - tokens_used - prefix_tokens
        if remaining <= 0:
            chunks_dropped += 1
            context_truncated = True
            continue

        text = _context_text_without_prior_overlap(
            row, selected_matches, identity_cache=identity_cache
        )
        text_tokens = count_tokens(text, encoding)
        selected_text = text
        if text_tokens > remaining:
            selected_text = truncate_to_tokens(text, remaining, encoding)
            text_tokens = count_tokens(selected_text, encoding)
            context_truncated = True
        if not selected_text:
            chunks_dropped += 1
            context_truncated = True
            continue

        line = prefix + selected_text
        line_tokens = prefix_tokens + text_tokens
        selected_row = dict(row)
        selected_row["text"] = selected_text
        citation = _citation_from_row({**row, "text": selected_text})
        selected_matches.append(selected_row)
        citations.append(citation)
        context_lines.append(line)
        tokens_used += line_tokens

    return (
        selected_matches,
        citations,
        context_lines,
        tokens_used,
        chunks_dropped,
        context_truncated,
    )


def _context_text_without_prior_overlap(
    row: Mapping[str, Any],
    selected_matches: Sequence[Mapping[str, Any]],
    *,
    identity_cache: dict[tuple[str, int], tuple[str, int, str, int | None] | None],
) -> str:
    """Remove exact token-window overlap already represented in selected context."""
    text = str(row.get("text", ""))
    identity = _context_chunk_identity(row, cache=identity_cache)
    if identity is None:
        return text
    memory_id, chunk_index, message_hash, token_window_index = identity

    for prior in selected_matches:
        prior_identity = _context_chunk_identity(prior, cache=identity_cache)
        if prior_identity is None:
            continue
        (
            prior_memory_id,
            prior_chunk_index,
            prior_message_hash,
            prior_token_window_index,
        ) = prior_identity
        if memory_id != prior_memory_id or message_hash != prior_message_hash:
            continue
        if abs(chunk_index - prior_chunk_index) != 1:
            continue
        if (
            token_window_index is not None
            and prior_token_window_index is not None
            and abs(token_window_index - prior_token_window_index) != 1
        ):
            continue

        prior_text = str(prior.get("text", ""))
        if chunk_index > prior_chunk_index:
            text = _trim_exact_prefix_overlap(text, prior_text)
        else:
            text = _trim_exact_suffix_overlap(text, prior_text)
    return text


def _context_chunk_identity(
    row: Mapping[str, Any],
    *,
    cache: dict[tuple[str, int], tuple[str, int, str, int | None] | None],
) -> tuple[str, int, str, int | None] | None:
    memory_id = str(row.get("id", ""))
    if not memory_id:
        return None
    chunk_index = int(row.get("chunk_index", 0))
    key = (memory_id, chunk_index)
    if key in cache:
        return cache[key]
    cache[key] = None
    conversation = row.get("conversation")
    if not isinstance(conversation, Mapping):
        return None
    metadata = conversation.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    chunks = metadata.get(MetadataField.INDEX_CHUNKS.value)
    if not isinstance(chunks, list):
        return None
    for chunk in chunks:
        if not isinstance(chunk, Mapping):
            continue
        manifest_index = int(chunk.get(IndexChunkField.CHUNK_INDEX.value, -1))
        message_hash = str(chunk.get(IndexChunkField.MESSAGE_HASH.value, ""))
        if not message_hash:
            continue
        raw_window_index = chunk.get(IndexChunkField.TOKEN_WINDOW_INDEX.value)
        window_index = int(raw_window_index) if isinstance(raw_window_index, int) else None
        cache[(memory_id, manifest_index)] = (
            memory_id,
            manifest_index,
            message_hash,
            window_index,
        )
    return cache.get(key)


def _trim_exact_prefix_overlap(text: str, prior_text: str) -> str:
    overlap = _longest_exact_edge_overlap(prior_text, text)
    if overlap == 0 or overlap == len(text) or overlap == len(prior_text):
        return text
    return text[overlap:].lstrip()


def _trim_exact_suffix_overlap(text: str, prior_text: str) -> str:
    overlap = _longest_exact_edge_overlap(text, prior_text)
    if overlap == 0 or overlap == len(text) or overlap == len(prior_text):
        return text
    return text[:-overlap].rstrip()


def _longest_exact_edge_overlap(left: str, right: str) -> int:
    if not left or not right:
        return 0
    prefix_lengths = [0] * len(right)
    matched = 0
    for index in range(1, len(right)):
        while matched and right[index] != right[matched]:
            matched = prefix_lengths[matched - 1]
        if right[index] == right[matched]:
            matched += 1
            prefix_lengths[index] = matched

    matched = 0
    for index, character in enumerate(left):
        while matched and character != right[matched]:
            matched = prefix_lengths[matched - 1]
        if character == right[matched]:
            matched += 1
        if matched == len(right) and index != len(left) - 1:
            matched = prefix_lengths[matched - 1]
    overlap = right[:matched]
    left_start = len(left) - matched
    splits_left_token = (
        matched > 0
        and left_start > 0
        and left[left_start - 1].isalnum()
        and left[left_start].isalnum()
    )
    splits_right_token = (
        matched > 0
        and matched < len(right)
        and right[matched - 1].isalnum()
        and right[matched].isalnum()
    )
    return (
        matched
        if overlap.strip()
        and re.search(r"\w", overlap)
        and not splits_left_token
        and not splits_right_token
        else 0
    )


def _confidence_from_matches(matches: list[dict[str, Any]]) -> str:
    if not matches:
        return "none"
    best = min(float(row.get("score", 0.0)) for row in matches)
    if best <= 1.0:
        return "high"
    if best <= 4.0:
        return "medium"
    return "low"


def _confidence_from_context(matches: list[dict[str, Any]], *, context_truncated: bool) -> str:
    if not matches:
        return "none"
    if context_truncated:
        return "low"
    return _confidence_from_matches(matches)


def _provenance_from_matches(
    matches: list[dict[str, Any]], citations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    used = {(str(item.get("id")), int(item.get("chunk_index", 0))) for item in citations}
    grouped: dict[str, dict[str, Any]] = {}
    for row in matches:
        memory_id = str(row.get("id", ""))
        if not memory_id:
            continue
        conversation = row.get("conversation")
        item = grouped.setdefault(
            memory_id,
            {
                "conversation_id": memory_id,
                "source": conversation.get("source") if isinstance(conversation, dict) else None,
                "title": conversation.get("title") if isinstance(conversation, dict) else None,
                "stored_at": conversation.get("timestamp")
                if isinstance(conversation, dict)
                else None,
                "matching_chunks": 0,
                "used_in_answer": False,
            },
        )
        item["matching_chunks"] += int(row.get("matching_chunks", 1))
        if (memory_id, int(row.get("chunk_index", 0))) in used:
            item["used_in_answer"] = True
    return list(grouped.values())


def _chunk_evidence_from_matches(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "chunk",
            "conversation_id": row.get("id"),
            "chunk_index": int(row.get("chunk_index", 0)),
            "role": row.get("role"),
            "text": row.get("text"),
            "score": row.get("score"),
            "used_in_answer": True,
        }
        for row in matches
    ]


def _confidence_reason_from_matches(
    matches: list[dict[str, Any]], *, context_truncated: bool = False
) -> str:
    if context_truncated:
        return "Retrieved memory was truncated by the context budget."
    if not matches:
        return "No retrieved chunks were used."
    return "Answer built from ranked retrieved conversation chunks."


def _store_facts_for_conversation(conversation: dict[str, Any]) -> None:
    facts = extract_facts(conversation)
    _store_facts(facts)


def _store_facts_for_messages(
    conversation: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    start_message_index: int,
) -> None:
    facts = extract_facts_from_messages(
        conversation,
        messages,
        start_message_index=start_message_index,
    )
    _store_facts(facts)


def _store_facts(facts: list[dict[str, Any]]) -> None:
    if not facts:
        return
    store = _runtime().metadata_store
    if hasattr(store, "insert_facts"):
        store.insert_facts(facts)
        return
    existing = getattr(store, "_facts", [])
    if not isinstance(existing, list):
        existing = []
    active = [fact for fact in existing if fact.get("deleted_at") is None]
    for fact in facts:
        _apply_in_memory_fact_supersession(active, fact)
        active.append(fact)
    setattr(store, "_facts", active)


def _store_graph_for_conversation(conversation: dict[str, Any]) -> dict[str, int]:
    messages = conversation.get("messages", [])
    return _store_graph_for_messages(
        conversation,
        messages if isinstance(messages, list) else [],
        start_message_index=0,
    )


def _store_graph_for_messages(
    conversation: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    start_message_index: int,
) -> dict[str, int]:
    runtime = _runtime()
    if not runtime.graph_enabled:
        return {"entities": 0, "relationships": 0}
    graph = extract_memory_graph(
        conversation,
        messages=messages,
        start_message_index=start_message_index,
    )
    entities = graph["entities"]
    relationships = graph["relationships"]
    if not entities and not relationships:
        return {"entities": 0, "relationships": 0}
    store = runtime.metadata_store
    if hasattr(store, "upsert_graph_records"):
        store.upsert_graph_records(entities=entities, relationships=relationships)
    else:
        _store_graph_in_memory(store, entities=entities, relationships=relationships)
    return {"entities": len(entities), "relationships": len(relationships)}


def _with_graph_counts(result: dict[str, Any], graph_counts: dict[str, int]) -> dict[str, Any]:
    if graph_counts["entities"] or graph_counts["relationships"]:
        result["graph"] = graph_counts
    return result


def _store_graph_in_memory(
    store: Any, *, entities: list[dict[str, Any]], relationships: list[dict[str, Any]]
) -> None:
    existing_entities = {
        str(entity["id"]): dict(entity)
        for entity in getattr(store, "_graph_entities", [])
        if isinstance(entity, dict) and "id" in entity
    }
    existing_relationships = {
        str(relationship["id"]): dict(relationship)
        for relationship in getattr(store, "_graph_relationships", [])
        if isinstance(relationship, dict) and "id" in relationship
    }
    for entity in entities:
        existing_entities[str(entity["id"])] = dict(entity)
    for relationship in relationships:
        _apply_in_memory_relationship_supersession(existing_relationships, relationship)
        existing_relationships[str(relationship["id"])] = dict(relationship)
    setattr(store, "_graph_entities", list(existing_entities.values()))
    setattr(store, "_graph_relationships", list(existing_relationships.values()))


def _apply_in_memory_relationship_supersession(
    existing: dict[str, dict[str, Any]], relationship: dict[str, Any]
) -> None:
    conflict_group = relationship.get("conflict_group")
    if not conflict_group:
        return
    for current in existing.values():
        if (
            current.get("conflict_group") == conflict_group
            and current.get("id") != relationship.get("id")
            and current.get("object") != relationship.get("object")
            and current.get("owner_id") == relationship.get("owner_id")
            and current.get("project_id") == relationship.get("project_id")
            and not current.get("superseded_by")
        ):
            current["superseded_by"] = relationship["id"]
            current["updated_at"] = relationship.get("updated_at")


def extract_facts(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    messages = conversation.get("messages", [])
    return extract_facts_from_messages(
        conversation,
        messages if isinstance(messages, list) else [],
        start_message_index=0,
    )


def extract_facts_from_messages(
    conversation: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    start_message_index: int,
) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    for offset, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        message_index = start_message_index + offset
        text = str(message.get("text", ""))
        for fact in _extract_message_facts(
            text,
            conversation=conversation,
            message_index=message_index,
            source_role=str(message.get("role", "")),
        ):
            facts.append(fact)
    facts.extend(_topic_facts(conversation, messages, start_message_index=start_message_index))
    facts.extend(
        _external_extracted_facts(conversation, messages, start_message_index=start_message_index)
    )
    validated = [
        validated_fact
        for fact in facts
        if (
            validated_fact := validate_fact_candidate(
                fact,
                messages,
                start_message_index=start_message_index,
            )
        )
        is not None
    ]
    return _dedupe_facts(validated)


def _extract_message_facts(
    text: str, *, conversation: dict[str, Any], message_index: int, source_role: str
) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    correction_spans: list[tuple[int, int]] = []
    for correction in _fact_correction_matches(text):
        correction_spans.append(correction.span)
        predicate, object_value = _corrected_fact_shape(
            correction.item,
            correction.new_value,
        )
        facts.append(
            _fact(
                subject=_FactSubject.USER.value,
                predicate=predicate,
                object_value=object_value,
                conversation=conversation,
                message_index=message_index,
                qualifiers=_fact_correction_qualifiers(correction),
                source_role=source_role,
                **_fact_extraction_metadata(
                    text,
                    message_index=message_index,
                    source_role=source_role,
                    evidence_span=correction.span,
                    rule_identifier="correction:direct",
                    trusted_correction=True,
                ),
            )
        )
    for rule_name, pattern in _FACT_RULES:
        for match in pattern.finditer(text):
            if _span_overlaps(match.span(), correction_spans):
                continue
            if rule_name == _FactRuleName.OWN:
                object_value = _clean_fact_object(match.group(FactField.OBJECT.value))
                facts.append(
                    _fact(
                        subject=_FactSubject.USER.value,
                        predicate=_owned_item_predicate(object_value),
                        object_value=object_value,
                        conversation=conversation,
                        message_index=message_index,
                        qualifiers=_owned_item_qualifiers(object_value),
                        source_role=source_role,
                        **_fact_extraction_metadata(
                            text,
                            message_index=message_index,
                            source_role=source_role,
                            evidence_span=match.span(),
                            rule_identifier=f"rule:{rule_name.value}",
                        ),
                    )
                )
            elif rule_name == _FactRuleName.FAVORITE:
                name = _normalize_predicate_part(match.group("name"))
                object_value = _clean_fact_object(match.group("object"))
                if _has_inline_correction(object_value):
                    continue
                facts.append(
                    _fact(
                        subject=_FactSubject.USER.value,
                        predicate=f"{_FactPredicatePrefix.FAVORITE.value}{name}",
                        object_value=object_value,
                        conversation=conversation,
                        message_index=message_index,
                        source_role=source_role,
                        **_fact_extraction_metadata(
                            text,
                            message_index=message_index,
                            source_role=source_role,
                            evidence_span=match.span(),
                            rule_identifier=f"rule:{rule_name.value}",
                        ),
                    )
                )
            elif rule_name == _FactRuleName.LIKES:
                facts.append(
                    _fact(
                        subject=_FactSubject.USER.value,
                        predicate=_FactPredicate.LIKES.value,
                        object_value=_clean_fact_object(match.group("object")),
                        conversation=conversation,
                        message_index=message_index,
                        qualifiers={_FactQualifierKey.PREFERENCE.value: "positive"},
                        source_role=source_role,
                        **_fact_extraction_metadata(
                            text,
                            message_index=message_index,
                            source_role=source_role,
                            evidence_span=match.span(),
                            rule_identifier=f"rule:{rule_name.value}",
                        ),
                    )
                )
            elif rule_name == _FactRuleName.SUBJECT_CREATOR:
                facts.append(
                    _fact(
                        subject=match.group("subject").strip(),
                        predicate=_FactPredicate.CREATOR.value,
                        object_value=_clean_fact_object(match.group("object")),
                        conversation=conversation,
                        message_index=message_index,
                        source_role=source_role,
                        **_fact_extraction_metadata(
                            text,
                            message_index=message_index,
                            source_role=source_role,
                            evidence_span=match.span(),
                            rule_identifier=f"rule:{rule_name.value}",
                        ),
                    )
                )
            elif rule_name in {
                _FactRuleName.CREATOR,
                _FactRuleName.COMMAND_NAME,
                _FactRuleName.INDEXING_STRATEGY,
            }:
                facts.append(
                    _fact(
                        subject=_project_subject(conversation),
                        predicate=rule_name.value,
                        object_value=_clean_fact_object(match.group("object")),
                        conversation=conversation,
                        message_index=message_index,
                        source_role=source_role,
                        **_fact_extraction_metadata(
                            text,
                            message_index=message_index,
                            source_role=source_role,
                            evidence_span=match.span(),
                            rule_identifier=f"rule:{rule_name.value}",
                        ),
                    )
                )
            elif rule_name in {
                _FactRuleName.PROFILE_NAME,
                _FactRuleName.PROFILE_IDENTITY,
                _FactRuleName.PROFILE_ROLE,
                _FactRuleName.PROFILE_LOCATION,
            }:
                object_value = _clean_fact_object(match.group("object"))
                if rule_name == _FactRuleName.PROFILE_NAME:
                    object_value = _clean_profile_name(object_value)
                facts.append(
                    _fact(
                        subject=_FactSubject.USER.value,
                        predicate=rule_name.value,
                        object_value=object_value,
                        conversation=conversation,
                        message_index=message_index,
                        source_role=source_role,
                        **_fact_extraction_metadata(
                            text,
                            message_index=message_index,
                            source_role=source_role,
                            evidence_span=match.span(),
                            rule_identifier=f"rule:{rule_name.value}",
                        ),
                    )
                )
            elif rule_name in {
                _FactRuleName.PROJECT_ATTRIBUTE,
                _FactRuleName.PROJECT_ATTRIBUTE_CHANGE,
            }:
                subject = match.group(FactField.SUBJECT.value).strip()
                object_value = _clean_fact_object(match.group(FactField.OBJECT.value))
                if _should_skip_project_attribute_fact(subject, object_value):
                    continue
                facts.append(
                    _fact(
                        subject=subject,
                        predicate=_FactPredicate.DESCRIPTION.value,
                        object_value=object_value,
                        conversation=conversation,
                        message_index=message_index,
                        source_role=source_role,
                        **_fact_extraction_metadata(
                            text,
                            message_index=message_index,
                            source_role=source_role,
                            evidence_span=match.span(),
                            rule_identifier=f"rule:{rule_name.value}",
                        ),
                    )
                )
    return _dedupe_facts(facts)


def _fact_correction_matches(text: str) -> list[_FactCorrectionMatch]:
    corrections: list[_FactCorrectionMatch] = []
    for pattern in (_FACT_CORRECTION_RE, _FACT_REPLACES_CORRECTION_RE):
        for match in pattern.finditer(text):
            span = match.span()
            if _span_overlaps(span, [correction.span for correction in corrections]):
                continue
            corrections.append(
                _FactCorrectionMatch(
                    span=span,
                    item=_clean_fact_object(match.group(_FactCorrectionGroup.ITEM.value)),
                    new_value=_clean_fact_object(match.group(_FactCorrectionGroup.NEW_VALUE.value)),
                    old_value=_clean_fact_object(match.group(_FactCorrectionGroup.OLD_VALUE.value)),
                )
            )
    corrections.sort(key=lambda correction: correction.span[0])
    return corrections


def _span_overlaps(span: tuple[int, int], spans: Sequence[tuple[int, int]]) -> bool:
    start, end = span
    return any(start < other_end and other_start < end for other_start, other_end in spans)


def _corrected_fact_shape(item: str, new_value: str) -> tuple[str, str]:
    item = _clean_fact_object(item)
    new_value = _clean_fact_object(new_value)
    preference_prefix = next(
        (
            prefix.value
            for prefix in (_FactItemPrefix.FAVORITE, _FactItemPrefix.PREFERRED)
            if item.lower().startswith(prefix.value)
        ),
        None,
    )
    if preference_prefix is not None:
        favorite_name = item[len(preference_prefix) :].strip()
        predicate = (
            f"{_FactPredicatePrefix.FAVORITE.value}{_normalize_predicate_part(favorite_name)}"
        )
        return predicate, new_value
    return _owned_item_predicate(item), f"{item} is {new_value}"


def _has_inline_correction(value: str) -> bool:
    return _FACT_INLINE_CORRECTION_RE.search(value) is not None


def _should_skip_project_attribute_fact(subject: str, object_value: str) -> bool:
    subject_lower = subject.lower()
    if subject_lower in {"i", "my", "the", "this"}:
        return True
    if _has_inline_correction(object_value):
        return True
    subject_tokens = set(_query_tokens(subject, limit=None))
    return bool(subject_tokens.intersection(_NOISY_PROJECT_ATTRIBUTE_SUBJECT_TOKENS))


def _topic_facts(
    conversation: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    start_message_index: int,
) -> list[dict[str, Any]]:
    topics = infer_topics(messages)
    facts: list[dict[str, Any]] = []
    for topic in topics:
        evidence = next(
            (
                (offset, match, str(message.get("role", "")), text)
                for offset, message in enumerate(messages)
                if isinstance(message, dict)
                for text in [str(message.get("text", ""))]
                for candidate_topic, pattern in _TOPIC_PATTERNS
                if candidate_topic == topic
                if (match := pattern.search(text)) is not None
            ),
            None,
        )
        if evidence is None:
            continue
        offset, match, source_role, text = evidence
        message_index = start_message_index + offset
        facts.append(
            _fact(
                subject=_FactSubject.USER.value,
                predicate=_FactPredicate.RECURRING_TOPIC.value,
                object_value=topic,
                conversation=conversation,
                message_index=message_index,
                qualifiers={_FactQualifierKey.TOPIC.value: topic},
                source_role=source_role,
                **_fact_extraction_metadata(
                    text,
                    message_index=message_index,
                    source_role=source_role,
                    evidence_span=match.span(),
                    rule_identifier=f"topic:{topic}",
                ),
            )
        )
    return facts


def _external_extracted_facts(
    conversation: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    start_message_index: int,
) -> list[dict[str, Any]]:
    extractor = _runtime().fact_extractor
    if not callable(extractor):
        return []
    try:
        raw_facts = extractor(conversation=conversation, messages=messages)
    except Exception:
        return []
    if not isinstance(raw_facts, list):
        return []
    facts: list[dict[str, Any]] = []
    for raw in raw_facts[:100]:
        try:
            candidate = ExternalFactCandidate.model_validate(raw)
        except ValueError:
            continue
        if any(index >= len(messages) for index in candidate.source_message_indexes):
            continue
        relative_index = candidate.evidence_span.message_index
        if relative_index >= len(messages):
            continue
        message = messages[relative_index]
        if not isinstance(message, dict):
            continue
        message_index = start_message_index + relative_index
        source_role = str(message.get("role", ""))
        text = str(message.get("text", ""))
        facts.append(
            _fact(
                subject=candidate.subject,
                predicate=candidate.predicate,
                object_value=candidate.object,
                conversation=conversation,
                message_index=message_index,
                source_message_indexes=[
                    start_message_index + index
                    for index in candidate.source_message_indexes
                    if index < len(messages)
                ],
                qualifiers=candidate.qualifiers,
                source_role=source_role,
                **_fact_extraction_metadata(
                    text,
                    message_index=message_index,
                    source_role=source_role,
                    evidence_span=(candidate.evidence_span.start, candidate.evidence_span.end),
                    extractor_name=candidate.extractor_name,
                    extractor_version=candidate.extractor_version,
                    rule_identifier=candidate.rule_identifier,
                ),
            )
        )
    return facts


def _fact_extraction_metadata(
    text: str,
    *,
    message_index: int,
    source_role: str,
    evidence_span: tuple[int, int],
    rule_identifier: str,
    extractor_name: str = "deterministic_rules",
    extractor_version: str = "1",
    trusted_correction: bool = False,
) -> dict[str, Any]:
    return {
        "assertion_type": classify_assertion(text, evidence_span).value,
        "evidence_span": {
            "message_index": message_index,
            "start": evidence_span[0],
            "end": evidence_span[1],
        },
        "extractor_name": extractor_name,
        "extractor_version": extractor_version,
        "rule_identifier": rule_identifier,
        "_trusted_correction": trusted_correction,
    }


def _fact(
    *,
    subject: str,
    predicate: str,
    object_value: str,
    conversation: dict[str, Any],
    message_index: int,
    source_message_indexes: Sequence[int] | None = None,
    qualifiers: dict[str, Any] | None = None,
    source_role: str | None = None,
    assertion_type: str,
    evidence_span: dict[str, int],
    extractor_name: str,
    extractor_version: str,
    rule_identifier: str,
    _trusted_correction: bool = False,
) -> dict[str, Any]:
    now = _utc_now_iso()
    source_id = str(conversation.get("id", ""))
    identity = f"{subject}\n{predicate}\n{object_value}\n{source_id}\n{message_index}"
    fact_id = "fact-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    normalized_qualifiers = dict(qualifiers or {})
    if source_role in {_FactSourceRole.USER.value, _FactSourceRole.ASSISTANT.value}:
        normalized_qualifiers.setdefault(_FactQualifierKey.SOURCE_ROLE.value, source_role)
    normalized_qualifiers[_FactQualifierKey.EXTRACTION.value] = {
        FactField.ASSERTION_TYPE.value: assertion_type,
        FactField.EVIDENCE_SPAN.value: evidence_span,
        FactField.EXTRACTOR_NAME.value: extractor_name,
        FactField.EXTRACTOR_VERSION.value: extractor_version,
        FactField.RULE_IDENTIFIER.value: rule_identifier,
        FactField.SOURCE_ROLE.value: source_role or "",
    }
    if _trusted_correction:
        normalized_qualifiers[_FactQualifierKey.EXTRACTION.value][
            "_trusted_correction"
        ] = True
    normalized_qualifiers.update(_save_intent_qualifiers(conversation))
    object_normalized, normalization = _normalize_fact_object(
        predicate=predicate, object_value=object_value
    )
    if normalization:
        normalized_qualifiers[_FactQualifierKey.NORMALIZATION.value] = normalization
    fact = {
        FactField.ID.value: fact_id,
        FactField.SUBJECT.value: subject,
        FactField.PREDICATE.value: predicate,
        FactField.OBJECT.value: object_value,
        FactField.QUALIFIERS.value: normalized_qualifiers,
        FactField.CONFIDENCE.value: "medium",
        FactField.LAST_CONFIRMED_AT.value: now,
        FactField.SOURCE_CONVERSATION_ID.value: source_id,
        "owner_id": _owner_id_from_conversation(conversation),
        "project_id": _project_id_from_conversation(conversation),
        FactField.SOURCE_MESSAGE_INDEXES.value: list(source_message_indexes or [message_index]),
        FactField.CREATED_AT.value: now,
        FactField.UPDATED_AT.value: now,
        FactField.SUPERSEDED_BY.value: None,
        FactField.SUPERSEDED_AT.value: None,
        FactField.DELETED_AT.value: None,
    }
    fact[FactField.OBJECT_RAW.value] = object_value
    fact[FactField.OBJECT_NORMALIZED.value] = object_normalized
    fact[FactField.SOURCE_QUALITY.value] = _source_quality_for_fact(fact)
    fact[FactField.CONFIDENCE_REASON.value] = _confidence_reason_for_fact(fact)
    return fact


def _save_intent_qualifiers(conversation: dict[str, Any]) -> dict[str, str]:
    metadata = conversation.get("metadata", {})
    if not isinstance(metadata, dict):
        return {}
    qualifiers: dict[str, str] = {}
    for key in (
        _FactQualifierKey.SAVE_INTENT,
        _FactQualifierKey.SAVE_INTENT_SOURCE,
        _FactQualifierKey.SAVE_INTENT_EVIDENCE,
    ):
        value = metadata.get(key.value)
        if value is not None and str(value):
            qualifiers[key.value] = str(value)
    return qualifiers


def _fact_qualifier_value(fact: dict[str, Any], key: str) -> str | None:
    direct = fact.get(key)
    if direct is not None and str(direct):
        return str(direct)
    qualifiers = fact.get(FactField.QUALIFIERS.value)
    if not isinstance(qualifiers, dict):
        return None
    value = qualifiers.get(key)
    return str(value) if value is not None and str(value) else None


def _fact_save_intent_fields(fact: dict[str, Any]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for key in (_FactQualifierKey.SAVE_INTENT, _FactQualifierKey.SAVE_INTENT_SOURCE):
        value = _fact_qualifier_value(fact, key.value)
        if value:
            fields[key.value] = value
    return fields


def _answer_from_facts(
    question: str,
    *,
    top_k: int,
    result_mode: str,
    owner_id: str | None = None,
    project_id: str | None = None,
    filters: ConversationFilters | None = None,
    include_context: bool = True,
) -> dict[str, Any] | None:
    filters = filters or ConversationFilters()
    candidates: list[dict[str, Any]] = []
    for query in _fact_answer_queries(question):
        candidates = _candidate_facts_for_question(
            question=question,
            query=query,
            owner_id=owner_id,
            project_id=project_id,
            filters=filters,
        )
        if candidates:
            break
    if not candidates:
        return None
    source_conversations = _source_conversations_for_facts(candidates)
    public_timeline = [
        _public_fact(fact, source_conversations=source_conversations) for fact in candidates
    ]
    projection = FactTimelineProjector().project(public_timeline)
    selected_entries = list(projection.unique_latest_entries)
    if not selected_entries:
        return None
    needs_context = _fact_question_needs_context(question)
    basis = (
        _AskAnswerBasis.CONFLICT.value
        if projection.has_latest_conflict
        else (
            _AskAnswerBasis.MIXED.value
            if needs_context and include_context
            else _AskAnswerBasis.FACT_LAYER.value
        )
    )
    return _build_fact_answer(
        question=question,
        selected_entries=selected_entries,
        projection=projection,
        basis=basis,
        top_k=top_k,
        result_mode=result_mode,
        owner_id=owner_id,
        project_id=project_id,
        filters=filters,
    )


def _fact_answer_fast_path(fact_answer: Mapping[str, Any], *, question: str) -> bool:
    if fact_answer.get(_AskResponseKey.ANSWER_BASIS.value) != _AskAnswerBasis.FACT_LAYER.value:
        return False
    if _fact_question_needs_context(question):
        return False
    facts = fact_answer.get(_AskResponseKey.FACTS.value)
    if not isinstance(facts, list) or not facts:
        return False
    authoritative = {"direct_user_statement", "corrected_by_user"}
    return all(
        isinstance(fact, dict)
        and fact.get(FactField.CONFIDENCE.value) == "high"
        and fact.get(FactField.SOURCE_QUALITY.value) in authoritative
        for fact in facts
    )


def _arbitrate_fact_and_chunk_evidence(
    *,
    fact_answer: dict[str, Any],
    matches: list[dict[str, Any]],
    question: str,
    top_k: int,
    max_context_tokens: int | None,
) -> dict[str, Any]:
    if not matches:
        return fact_answer
    candidates = _rank_evidence_candidates(fact_answer=fact_answer, matches=matches)
    ranked_chunks = [
        candidate.payload
        for candidate in candidates
        if candidate.kind == _EvidenceCandidateType.CHUNK
    ][:top_k]
    facts = fact_answer.get(_AskResponseKey.FACTS.value)
    active_facts = [fact for fact in facts if isinstance(fact, dict)] if isinstance(facts, list) else []
    direct_chunks = [
        row
        for row in ranked_chunks
        if row.get("role") == _FactSourceRole.USER.value
        and not _direct_memory_answer_snippet_is_question_echo(str(row.get("text", "")), question)
    ]
    supporting = [row for row in direct_chunks if _chunk_supports_facts(row, active_facts)]
    corrected_fact = any(
        fact.get(FactField.SOURCE_QUALITY.value) == "corrected_by_user" for fact in active_facts
    )
    fact_conflict = (
        fact_answer.get(_AskResponseKey.ANSWER_BASIS.value) == _AskAnswerBasis.CONFLICT.value
    )
    basis = (
        _AskAnswerBasis.CONFLICT.value
        if fact_conflict or (direct_chunks and not supporting and not corrected_fact)
        else _AskAnswerBasis.MIXED.value
    )
    selected, citations, budget_fields = _arbitration_context(
        ranked_chunks,
        max_context_tokens=max_context_tokens,
    )
    if not selected:
        return fact_answer
    result = dict(fact_answer)
    fact_citations = result.get(_AskResponseKey.CITATIONS.value)
    result[_AskResponseKey.RESULTS.value] = selected
    result[_AskResponseKey.CITATIONS.value] = (
        list(fact_citations) if isinstance(fact_citations, list) else []
    ) + citations
    fact_evidence = result.get(_AskResponseKey.EVIDENCE.value)
    fact_evidence = list(fact_evidence) if isinstance(fact_evidence, list) else []
    chunk_evidence = _chunk_evidence_from_matches(selected)
    result[_AskResponseKey.EVIDENCE.value] = fact_evidence + chunk_evidence
    result[_AskResponseKey.STRUCTURED_EVIDENCE.value] = {
        _StructuredEvidenceKey.FACTS.value: fact_evidence,
        _StructuredEvidenceKey.RESULTS.value: selected,
    }
    fact_provenance = result.get(_AskResponseKey.PROVENANCE.value)
    result[_AskResponseKey.PROVENANCE.value] = _merge_provenance(
        list(fact_provenance) if isinstance(fact_provenance, list) else [],
        _provenance_from_matches(selected, citations),
    )
    result[_AskResponseKey.ANSWER_BASIS.value] = basis
    if basis == _AskAnswerBasis.CONFLICT.value:
        fact_text = str(fact_answer.get(_AskResponseKey.ANSWER.value, ""))
        chunk_text = _direct_memory_answer_text(selected, question=question)
        result[_AskResponseKey.ANSWER.value] = (
            f"Evidence disagrees: normalized facts say {fact_text}; direct memory says {chunk_text}"
        )
        result[_AskResponseKey.CONFIDENCE.value] = "low"
        result[_AskResponseKey.CONFIDENCE_REASON.value] = (
            fact_answer.get(_AskResponseKey.CONFIDENCE_REASON.value)
            if fact_conflict
            else "Normalized facts and direct conversation evidence disagree."
        )
    else:
        result[_AskResponseKey.ANSWER.value] = (
            str(fact_answer.get(_AskResponseKey.ANSWER.value, ""))
            + "\nContext from memory:\n"
            + "\n".join(
                f"- [{row.get('id')}#{int(row.get('chunk_index', 0))}] {row.get('text', '')}"
                for row in selected
            )
        )
        weak_fact = any(
            fact.get(FactField.CONFIDENCE.value) != "high"
            or fact.get(FactField.SOURCE_QUALITY.value) == "assistant_statement"
            for fact in active_facts
        )
        result[_AskResponseKey.CONFIDENCE_REASON.value] = (
            "Weak normalized facts were corroborated by direct user conversation evidence."
            if supporting and weak_fact
            else "Normalized facts were compared with ranked conversation evidence."
        )
    result.update(budget_fields)
    return result


def _rank_evidence_candidates(
    *, fact_answer: Mapping[str, Any], matches: Sequence[dict[str, Any]]
) -> list[_EvidenceCandidate]:
    candidates: list[_EvidenceCandidate] = []
    facts = fact_answer.get(_AskResponseKey.FACTS.value)
    for index, fact in enumerate(facts if isinstance(facts, list) else []):
        if not isinstance(fact, dict):
            continue
        quality = str(fact.get(FactField.SOURCE_QUALITY.value, ""))
        candidates.append(
            _EvidenceCandidate(
                kind=_EvidenceCandidateType.FACT,
                payload=fact,
                relevance=1.0 / (index + 1),
                source_quality=1.0 if quality == "corrected_by_user" else 0.9 if quality == "direct_user_statement" else 0.5,
                confidence=float(fact.get(FactField.CONFIDENCE_SCORE.value, 0.5)),
                freshness_at=str(fact.get(FactField.LAST_CONFIRMED_AT.value, "")),
                correction_status=quality == "corrected_by_user",
                direct_support=quality in {"corrected_by_user", "direct_user_statement"},
            )
        )
    for index, row in enumerate(matches):
        conversation = row.get("conversation")
        role = str(row.get("role", ""))
        text = str(row.get("text", ""))
        candidates.append(
            _EvidenceCandidate(
                kind=_EvidenceCandidateType.CHUNK,
                payload=row,
                relevance=1.0 / (index + 1),
                source_quality=0.95 if role == _FactSourceRole.USER.value else 0.45,
                confidence=0.9 if role == _FactSourceRole.USER.value else 0.5,
                freshness_at=str(conversation.get("timestamp", "")) if isinstance(conversation, dict) else "",
                correction_status=bool(re.search(r"\b(?:actually|correction:)\b", text, re.IGNORECASE)),
                direct_support=role == _FactSourceRole.USER.value,
            )
        )
    return sorted(candidates, key=lambda candidate: candidate.rank_key, reverse=True)


def _chunk_supports_facts(row: Mapping[str, Any], facts: Sequence[Mapping[str, Any]]) -> bool:
    text = " ".join(str(row.get("text", "")).casefold().split())
    return any(
        " ".join(
            str(fact.get(FactField.OBJECT_NORMALIZED.value) or fact.get(FactField.OBJECT.value, ""))
            .casefold()
            .split()
        )
        in text
        for fact in facts
        if fact.get(FactField.OBJECT_NORMALIZED.value) or fact.get(FactField.OBJECT.value)
    )


def _arbitration_context(
    matches: list[dict[str, Any]], *, max_context_tokens: int | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    runtime = _runtime()
    if max_context_tokens is None and not runtime.tokenizer_enabled:
        return matches, [_citation_from_row(row) for row in matches], {}
    budget = max_context_tokens if max_context_tokens is not None else runtime.ask_max_context_tokens
    selected, citations, _lines, used, dropped, truncated = _select_ask_context(
        matches=matches,
        max_context_tokens=budget,
        encoding=runtime.tokenizer_encoding,
    )
    return selected, citations, {
        _AskResponseKey.CONTEXT_TOKENS_USED.value: used,
        _AskResponseKey.CHUNKS_SELECTED.value: len(selected),
        _AskResponseKey.CHUNKS_DROPPED.value: dropped,
        _AskResponseKey.CONTEXT_TRUNCATED.value: truncated,
        _AskResponseKey.TOKENIZER_USED.value: tokenizer_used(runtime.tokenizer_encoding),
    }


def _merge_provenance(
    facts: Sequence[dict[str, Any]], chunks: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for item in [*facts, *chunks]:
        conversation_id = str(item.get("conversation_id", ""))
        if conversation_id:
            merged[conversation_id] = {**merged.get(conversation_id, {}), **item}
    return list(merged.values())


def _build_fact_answer(
    *,
    question: str,
    selected_entries: Sequence[Any],
    projection: Any,
    basis: str,
    top_k: int,
    result_mode: str,
    owner_id: str | None,
    project_id: str | None,
    filters: ConversationFilters,
) -> dict[str, Any]:
    public_active = [entry.fact for entry in selected_entries]
    public_history = [entry.fact for entry in projection.historical_entries]
    confidence = (
        "low"
        if basis == _AskAnswerBasis.CONFLICT.value
        else str(public_active[0].get(FactField.CONFIDENCE.value, "medium"))
    )
    fact_evidence = [_fact_evidence(fact, used_in_answer=True) for fact in public_active]
    fact_evidence.extend(_fact_evidence(fact, used_in_answer=False) for fact in public_history)
    answer = _fact_answer_text(
        question,
        public_active,
        conflict=basis == _AskAnswerBasis.CONFLICT.value,
    )
    citations = [_fact_citation(fact) for fact in public_active]
    results: list[dict[str, Any]] = []
    if basis == _AskAnswerBasis.MIXED.value:
        search_result = _search_for_ask(
            question=question,
            top_k=top_k,
            result_mode=result_mode,
            owner_id=owner_id,
            project_id=project_id,
            filters=filters,
        )
        results = search_result.get("results", [])
        if isinstance(results, list):
            citations.extend(
                _citation_from_row(row) for row in results[:top_k] if isinstance(row, dict)
            )
            context = "\n".join(
                f"- [{row.get('id')}#{int(row.get('chunk_index', 0))}] {row.get('text', '')}"
                for row in results[:top_k]
                if isinstance(row, dict)
            )
            if context:
                answer = answer + "\nContext from memory:\n" + context
    return _enum_keyed_payload(
        {
            _AskResponseKey.STATUS: _AskResponseStatus.OK.value,
            _AskResponseKey.RESULTS: results,
            _AskResponseKey.ANSWER: answer,
            _AskResponseKey.CITATIONS: citations,
            _AskResponseKey.CONFIDENCE: confidence,
            _AskResponseKey.CONFIDENCE_REASON: _confidence_reason_for_facts(public_active, basis),
            _AskResponseKey.ANSWER_BASIS: basis,
            _AskResponseKey.PROVENANCE: _provenance_from_facts(public_active),
            _AskResponseKey.FACTS: public_active,
            _AskResponseKey.LATEST: projection.latest_payload(),
            _AskResponseKey.FACT_TIMELINE: projection.timeline_payload(),
            _AskResponseKey.EVIDENCE: fact_evidence,
            _AskResponseKey.STRUCTURED_EVIDENCE: _enum_keyed_payload(
                {
                    _StructuredEvidenceKey.FACTS: fact_evidence,
                    _StructuredEvidenceKey.RESULTS: results,
                }
            ),
        }
    )


def _fact_answer_queries(question: str) -> list[dict[str, str]]:
    queries: list[dict[str, str]] = []
    specific_query = _fact_query(question)
    if specific_query is not None:
        queries.append(specific_query)
    generic_query = _generic_fact_projection_query(question)
    if generic_query is not None and generic_query not in queries:
        queries.append(generic_query)
    return queries


def _candidate_facts_for_question(
    *,
    question: str,
    query: dict[str, str],
    owner_id: str | None,
    project_id: str | None,
    filters: ConversationFilters,
) -> list[dict[str, Any]]:
    text_query = query.get(_FactQueryKey.TEXT.value)
    facts = _search_facts(
        subject=(
            query.get(FactField.SUBJECT.value)
            if query.get(FactField.SUBJECT.value) == _FactSubject.USER.value
            else None
        ),
        predicate=query.get(FactField.PREDICATE.value),
        owner_id=owner_id,
        project_id=project_id,
        conversation_filters=filters,
        fact_filters=FactFilters.from_options(status="all" if text_query is not None else "active"),
    )
    if text_query is not None:
        return _generic_fact_projection_candidates(facts, text_query)
    facts = _filter_facts_for_question(facts, question, query)
    candidates = [fact for fact in facts if fact.get(FactField.DELETED_AT.value) is None]
    return _narrow_facts_for_question(candidates, question, query)


def _fact_query(question: str) -> dict[str, str] | None:
    lowered = question.lower()
    subject = _question_project_subject(question)
    if re.search(r"\b(?:what|which)\b.*\b(?:do i own|do i have|is mine)\b", lowered):
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: _FactPredicate.OWNS_ITEM.value,
        }
    if "who am i" in lowered or "what do you know about me" in lowered:
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: _FactPredicate.PROFILE_IDENTITY.value,
        }
    if "my name" in lowered or "what is my name" in lowered:
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: _FactPredicate.PROFILE_NAME.value,
        }
    if "where do i live" in lowered:
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: _FactPredicate.PROFILE_LOCATION.value,
        }
    if "what do i work as" in lowered or "my job" in lowered:
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: _FactPredicate.PROFILE_ROLE.value,
        }
    favorite_match = re.search(r"favorite\s+(?P<name>[A-Za-z0-9 _-]+)", question, re.IGNORECASE)
    if favorite_match:
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: (
                f"{_FactPredicatePrefix.FAVORITE.value}"
                f"{_normalize_predicate_part(favorite_match.group('name'))}"
            ),
        }
    if any(term in lowered for term in ("do i like", "i like", "prefer", "preference")):
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: _FactPredicate.LIKES.value,
        }
    if "topic" in lowered or "recurring" in lowered:
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: _FactPredicate.RECURRING_TOPIC.value,
        }
    if "command name" in lowered:
        query = {FactField.PREDICATE.value: _FactPredicate.COMMAND_NAME.value}
        if subject:
            query[FactField.SUBJECT.value] = subject
        return query
    if "indexing strategy" in lowered:
        query = {FactField.PREDICATE.value: _FactPredicate.INDEXING_STRATEGY.value}
        if subject:
            query[FactField.SUBJECT.value] = subject
        return query
    favorite = re.search(r"favorite\s+([A-Za-z0-9 _-]+)", lowered)
    if favorite:
        return {
            FactField.SUBJECT.value: _FactSubject.USER.value,
            FactField.PREDICATE.value: (
                f"{_FactPredicatePrefix.FAVORITE.value}"
                f"{_normalize_predicate_part(favorite.group(1))}"
            ),
        }
    if "creator" in lowered or "who created" in lowered:
        query = {FactField.PREDICATE.value: _FactPredicate.CREATOR.value}
        if subject:
            query[FactField.SUBJECT.value] = subject
        return query
    generic_attribute_query = _generic_attribute_query(question)
    if generic_attribute_query is not None:
        return generic_attribute_query
    return None


def _generic_fact_projection_query(question: str) -> dict[str, str] | None:
    if not _question_can_use_generic_fact_projection(question):
        return None
    return {_FactQueryKey.TEXT.value: question}


def _question_can_use_generic_fact_projection(question: str) -> bool:
    if _fact_question_needs_context(question):
        return False
    if not _looks_like_fact_projection_question(question):
        return False
    return bool(_fact_text_query_tokens(question))


def _looks_like_fact_projection_question(question: str) -> bool:
    normalized = question.strip().lower()
    if not normalized:
        return False
    return "?" in normalized or normalized.startswith(_GENERIC_FACT_PROJECTION_QUESTION_PREFIXES)


def _generic_attribute_query(question: str) -> dict[str, str] | None:
    match = _GENERIC_ATTRIBUTE_QUESTION_RE.search(question)
    if match is None:
        return None
    subject = _clean_generic_attribute_subject(match.group(FactField.SUBJECT.value))
    if _should_skip_generic_attribute_question_subject(subject):
        return None
    return {
        FactField.SUBJECT.value: subject,
        FactField.PREDICATE.value: _FactPredicate.DESCRIPTION.value,
    }


def _clean_generic_attribute_subject(value: str) -> str:
    stripped = _GENERIC_ATTRIBUTE_ARTICLE_RE.sub("", value.strip())
    return _clean_fact_object(stripped)


def _should_skip_generic_attribute_question_subject(subject: str) -> bool:
    if not subject:
        return True
    subject_lower = subject.lower()
    if subject_lower in {"i", "my", "the", "this"}:
        return True
    subject_tokens = set(_query_tokens(subject, limit=None))
    return bool(subject_tokens.intersection(_NOISY_PROJECT_ATTRIBUTE_SUBJECT_TOKENS))


def _question_project_subject(question: str) -> str | None:
    patterns = [
        r"\b(?:who created|creator of|for|about)\s+(?P<subject>[A-Z][A-Za-z0-9 _-]{1,80})",
        r"\b(?P<subject>[A-Z][A-Za-z0-9 _-]{1,80})\?",
    ]
    for pattern in patterns:
        match = re.search(pattern, question)
        if match:
            return match.group("subject").strip(" ?.")
    return None


def _filter_facts_for_question(
    facts: list[dict[str, Any]], question: str, query: dict[str, str]
) -> list[dict[str, Any]]:
    subject = query.get(FactField.SUBJECT.value)
    if not subject:
        return facts
    subject_tokens = set(_query_tokens(subject))
    if not subject_tokens:
        return facts
    filtered = [
        fact
        for fact in facts
        if subject_tokens.issubset(set(_query_tokens(str(fact.get(FactField.SUBJECT.value, "")))))
    ]
    if filtered:
        return filtered
    subject_identity_tokens = _fact_identity_tokens(subject)
    if subject_identity_tokens:
        return []
    question_tokens = set(_query_tokens(question))
    return [
        fact
        for fact in facts
        if set(_query_tokens(str(fact.get(FactField.SUBJECT.value, "")))).intersection(
            question_tokens
        )
    ] or facts


def _narrow_facts_for_question(
    facts: list[dict[str, Any]], question: str, query: dict[str, str]
) -> list[dict[str, Any]]:
    if len(facts) < 2:
        return facts
    question_tokens = _specific_fact_question_tokens(question, query)
    if not question_tokens:
        return facts
    source_conversations = _source_conversations_for_facts(facts)
    conversation_search_texts: dict[int, str] = {}
    scored = [
        (
            _fact_question_overlap_score(
                fact,
                question_tokens,
                source_conversations=source_conversations,
                conversation_search_texts=conversation_search_texts,
            ),
            index,
            fact,
        )
        for index, fact in enumerate(facts)
    ]
    best_score = max(score for score, _index, _fact in scored)
    if best_score <= 0:
        return facts
    narrowed = [fact for score, _index, fact in scored if score == best_score]
    return narrowed if len(narrowed) < len(facts) else facts


def _generic_fact_projection_candidates(
    facts: list[dict[str, Any]], question: str
) -> list[dict[str, Any]]:
    active = [fact for fact in facts if fact.get(FactField.DELETED_AT.value) is None]
    ranked = _rank_facts_by_text_query(active, question, include_source_memory=False)
    ranked = _with_supersession_successors(ranked, active)
    if len(ranked) < 2:
        return ranked
    return _best_fact_projection_group(ranked, question, include_source_memory=False)


def _with_supersession_successors(
    ranked: list[dict[str, Any]], facts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    facts_by_id = {
        str(fact.get(FactField.ID.value)): fact for fact in facts if fact.get(FactField.ID.value)
    }
    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for fact in ranked:
        fact_id = str(fact.get(FactField.ID.value, ""))
        if fact_id and fact_id not in seen:
            output.append(fact)
            seen.add(fact_id)
        successor_id = str(fact.get(FactField.SUPERSEDED_BY.value) or "")
        successor = facts_by_id.get(successor_id)
        if successor is None or successor_id in seen:
            continue
        output.append(successor)
        seen.add(successor_id)
    return output


def _best_fact_projection_group(
    facts: list[dict[str, Any]],
    question: str,
    *,
    include_source_memory: bool = True,
) -> list[dict[str, Any]]:
    query_tokens = _fact_text_query_tokens(question)
    source_conversations = (
        _source_conversations_for_facts(facts) if include_source_memory else {}
    )
    conversation_search_texts: dict[int, str] = {}
    groups: dict[tuple[str, str], list[tuple[int, int, dict[str, Any]]]] = {}
    for index, fact in enumerate(facts):
        fact_tokens = set(
            _query_tokens(
                _fact_search_text(
                    fact,
                    include_source_memory=include_source_memory,
                    source_conversations=source_conversations,
                    conversation_search_texts=conversation_search_texts,
                ),
                limit=None,
            )
        )
        score = len(query_tokens.intersection(fact_tokens))
        key = (
            str(fact.get(FactField.SUBJECT.value, "")),
            str(fact.get(FactField.PREDICATE.value, "")),
        )
        groups.setdefault(key, []).append((score, index, fact))
    if not groups:
        return []
    best_group = min(
        groups.values(),
        key=lambda group: (
            -max(score for score, _index, _fact in group),
            -sum(score for score, _index, _fact in group),
            min(index for _score, index, _fact in group),
        ),
    )
    best_score = max(score for score, _index, _fact in best_group)
    if best_score <= 0:
        return []
    return [fact for _score, _index, fact in best_group]


def _specific_fact_question_tokens(question: str, query: dict[str, str]) -> set[str]:
    predicate_tokens = set(
        _query_tokens(
            query.get(FactField.PREDICATE.value, "").replace("_", " "),
            limit=None,
        )
    )
    subject_tokens = set(_query_tokens(query.get(FactField.SUBJECT.value, ""), limit=None))
    ignored_tokens = _FACT_QUESTION_STOPWORDS | predicate_tokens | subject_tokens
    return {token for token in _query_tokens(question, limit=None) if token not in ignored_tokens}


def _fact_question_overlap_score(
    fact: dict[str, Any],
    question_tokens: set[str],
    *,
    source_conversations: Mapping[str, dict[str, Any]] | None = None,
    conversation_search_texts: dict[int, str] | None = None,
) -> int:
    fact_tokens = set(
        _query_tokens(
            _fact_search_text(
                fact,
                source_conversations=source_conversations,
                conversation_search_texts=conversation_search_texts,
            ),
            limit=None,
        )
    )
    return len(question_tokens.intersection(fact_tokens))


def _fact_search_text(
    fact: dict[str, Any],
    *,
    include_source_memory: bool = True,
    source_conversations: Mapping[str, dict[str, Any]] | None = None,
    conversation_search_texts: dict[int, str] | None = None,
) -> str:
    parts = [
        str(fact.get(FactField.SUBJECT.value, "")),
        str(fact.get(FactField.PREDICATE.value, "")).replace("_", " "),
        str(fact.get(FactField.OBJECT.value, "")),
        str(fact.get(FactField.OBJECT_NORMALIZED.value, "")),
        str(fact.get(FactField.SOURCE_CONVERSATION_ID.value, "")),
    ]
    if include_source_memory:
        conversation = _source_conversation_for_fact(
            fact, source_conversations=source_conversations
        )
        if isinstance(conversation, dict):
            parts.append(
                _conversation_search_text_with_cache(
                    conversation, cache=conversation_search_texts
                )
            )
    return " ".join(parts)


def _rank_facts_by_text_query(
    facts: list[dict[str, Any]],
    query: str | None,
    *,
    include_source_memory: bool = True,
    source_conversations: Mapping[str, dict[str, Any]] | None = None,
    conversation_search_texts: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    if not query:
        return facts
    query_tokens = _fact_text_query_tokens(query)
    if not query_tokens:
        return facts
    identity_tokens = _fact_identity_tokens(query)
    minimum_overlap = _minimum_fact_text_query_overlap(query_tokens)
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for index, fact in enumerate(facts):
        fact_text = _fact_search_text(
            fact,
            include_source_memory=include_source_memory,
            source_conversations=source_conversations,
            conversation_search_texts=conversation_search_texts,
        )
        fact_tokens = set(_query_tokens(fact_text, limit=None))
        if identity_tokens and not identity_tokens.issubset(fact_tokens):
            continue
        overlap = len(query_tokens.intersection(fact_tokens))
        if overlap < minimum_overlap:
            continue
        scored.append((overlap, index, fact))
    return [fact for _score, _index, fact in sorted(scored, key=lambda row: (-row[0], row[1]))]


def _fact_text_query_tokens(query: str) -> set[str]:
    tokens = _query_tokens(query, limit=None)
    meaningful = {token for token in tokens if token not in _FACT_QUESTION_STOPWORDS}
    return meaningful or set(tokens)


def _fact_identity_tokens(query: str) -> set[str]:
    return {token for token in _query_tokens(query, limit=None) if _is_fact_identity_token(token)}


def _is_fact_identity_token(token: str) -> bool:
    return any(char.isdigit() for char in token) or "-" in token or "_" in token


def _minimum_fact_text_query_overlap(query_tokens: set[str]) -> int:
    if len(query_tokens) <= 2:
        return 1
    return max(2, (len(query_tokens) + 1) // 2)


def _fact_question_needs_context(question: str) -> bool:
    lowered = question.lower()
    return any(
        term in lowered for term in ("context", "source", "why", "when", "where did", "discuss")
    )


def _search_facts(
    subject: str | None = None,
    predicate: str | None = None,
    owner_id: str | None = None,
    project_id: str | None = None,
    conversation_filters: ConversationFilters | None = None,
    fact_filters: FactFilters | None = None,
) -> list[dict[str, Any]]:
    store = _runtime().metadata_store
    conversation_filters = conversation_filters or ConversationFilters()
    fact_filters = fact_filters or FactFilters()
    if hasattr(store, "search_facts"):
        facts = store.search_facts(
            subject=subject,
            predicate=predicate,
            include_superseded=fact_filters.include_superseded,
            project_id=project_id,
        )
        facts = [fact for fact in facts if _fact_allowed(fact, owner_id, project_id)]
    else:
        facts = getattr(store, "_facts", [])
        if not isinstance(facts, list):
            return []
        facts = [
            fact
            for fact in facts
            if isinstance(fact, dict)
            and (subject is None or str(fact.get(FactField.SUBJECT.value)) == subject)
            and (predicate is None or str(fact.get(FactField.PREDICATE.value)) == predicate)
            and _fact_allowed(fact, owner_id, project_id)
            and not fact.get(FactField.DELETED_AT.value)
        ]
    source_conversations = (
        _source_conversations_for_facts(facts)
        if conversation_filters.has_filters or fact_filters.source
        else {}
    )
    return [
        fact
        for fact in facts
        if _fact_matches_filters(
            fact,
            conversation_filters,
            fact_filters,
            source_conversations=source_conversations,
        )
    ]


def _fact_matches_filters(
    fact: dict[str, Any],
    conversation_filters: ConversationFilters,
    fact_filters: FactFilters,
    *,
    source_conversations: Mapping[str, dict[str, Any]] | None = None,
) -> bool:
    if fact_filters.status == "active" and fact.get(FactField.SUPERSEDED_BY.value):
        return False
    if fact_filters.status == "superseded" and not fact.get(FactField.SUPERSEDED_BY.value):
        return False
    if (
        fact_filters.confidence
        and str(fact.get(FactField.CONFIDENCE.value)) != fact_filters.confidence
    ):
        return False
    if (
        fact_filters.source_quality
        and str(fact.get(FactField.SOURCE_QUALITY.value)) != fact_filters.source_quality
    ):
        return False
    if (
        fact_filters.save_intent
        and _fact_qualifier_value(fact, _FactQualifierKey.SAVE_INTENT.value)
        != fact_filters.save_intent
    ):
        return False
    if (
        fact_filters.save_intent_source
        and _fact_qualifier_value(fact, _FactQualifierKey.SAVE_INTENT_SOURCE.value)
        != fact_filters.save_intent_source
    ):
        return False
    if not _datetime_in_range(
        str(fact.get(FactField.CREATED_AT.value, "")),
        date_from=fact_filters.date_from,
        date_to=fact_filters.date_to,
        field_name="fact.created_at",
    ):
        return False
    freshness = (
        fact.get(FactField.LAST_CONFIRMED_AT.value)
        or fact.get(FactField.UPDATED_AT.value)
        or fact.get(FactField.CREATED_AT.value)
    )
    if not _datetime_in_range(
        str(freshness or ""),
        date_from=fact_filters.freshness_from,
        date_to=fact_filters.freshness_to,
        field_name="fact.last_confirmed_at",
    ):
        return False
    if conversation_filters.has_filters or fact_filters.source:
        source_filters = conversation_filters
        if fact_filters.source and fact_filters.source != conversation_filters.source:
            source_filters = ConversationFilters.from_options(
                source=fact_filters.source,
                date_from=conversation_filters.date_from,
                date_to=conversation_filters.date_to,
                tags=conversation_filters.tags,
                thread_id=conversation_filters.thread_id,
                handoff_only=conversation_filters.handoff_only,
            )
        conversation = _source_conversation_for_fact(
            fact, source_conversations=source_conversations
        )
        if not _conversation_matches_filters(conversation, source_filters):
            return False
    return True


def fact_search(
    *,
    query: str | None = None,
    subject: str | None = None,
    predicate: str | None = None,
    include_superseded: bool = False,
    owner_id: str | None = None,
    project_id: str | None = None,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    confidence: str | None = None,
    status: str | None = None,
    source_quality: str | None = None,
    save_intent: str | None = None,
    save_intent_source: str | None = None,
    freshness_from: str | None = None,
    freshness_to: str | None = None,
) -> dict[str, Any]:
    fact_filters = FactFilters.from_options(
        query=query,
        source=source,
        date_from=date_from,
        date_to=date_to,
        confidence=confidence,
        status=status or ("all" if include_superseded else "active"),
        source_quality=source_quality,
        save_intent=save_intent,
        save_intent_source=save_intent_source,
        freshness_from=freshness_from,
        freshness_to=freshness_to,
    )
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_READER
    )
    store = _runtime().metadata_store
    if hasattr(store, "search_facts"):
        facts = store.search_facts(
            subject=subject,
            predicate=predicate,
            include_superseded=fact_filters.include_superseded,
            project_id=effective_project_id,
        )
        facts = [
            fact
            for fact in facts
            if _fact_allowed(fact, owner_id, effective_project_id)
        ]
    else:
        facts = getattr(store, "_facts", [])
        if not isinstance(facts, list):
            facts = []
        facts = [
            fact
            for fact in facts
            if isinstance(fact, dict)
            and (subject is None or str(fact.get(FactField.SUBJECT.value)) == subject)
            and (predicate is None or str(fact.get(FactField.PREDICATE.value)) == predicate)
            and _fact_allowed(fact, owner_id, effective_project_id)
            and not fact.get(FactField.DELETED_AT.value)
        ]
    source_conversations = _source_conversations_for_facts(facts)
    facts = [
        fact
        for fact in facts
        if _fact_matches_filters(
            fact,
            ConversationFilters(),
            fact_filters,
            source_conversations=source_conversations,
        )
    ]
    conversation_search_texts: dict[int, str] = {}
    facts = _rank_facts_by_text_query(
        facts,
        fact_filters.query,
        source_conversations=source_conversations,
        conversation_search_texts=conversation_search_texts,
    )
    return {
        "status": "ok",
        "results": [
            _public_fact(fact, source_conversations=source_conversations) for fact in facts
        ],
    }


def graph_entity_search(
    *,
    entity_type: str | None = None,
    name: str | None = None,
    owner_id: str | None = None,
    project_id: str | None = None,
    include_inactive: bool = False,
) -> dict[str, Any]:
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_READER
    )
    store = _runtime().metadata_store
    if hasattr(store, "search_graph_entities"):
        entities = store.search_graph_entities(
            entity_type=entity_type,
            name=name,
            owner_id=owner_id,
            project_id=effective_project_id,
            include_inactive=include_inactive,
        )
    else:
        entities = [
            entity
            for entity in getattr(store, "_graph_entities", [])
            if isinstance(entity, dict)
            and (entity_type is None or str(entity.get("entity_type")) == entity_type)
            and (
                name is None
                or str(entity.get("normalized_name")) == " ".join(name.strip().casefold().split())
            )
            and _record_allowed(entity, owner_id, effective_project_id)
            and (
                include_inactive
                or str(entity.get("review_status")) in {"active", "approved", "needs_review"}
            )
        ]
    return {"status": "ok", "results": entities}


def graph_relationship_search(
    *,
    subject: str | None = None,
    predicate: str | None = None,
    owner_id: str | None = None,
    project_id: str | None = None,
    include_superseded: bool = False,
) -> dict[str, Any]:
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_READER
    )
    store = _runtime().metadata_store
    if hasattr(store, "search_graph_relationships"):
        relationships = store.search_graph_relationships(
            subject=subject,
            predicate=predicate,
            owner_id=owner_id,
            project_id=effective_project_id,
            include_superseded=include_superseded,
        )
    else:
        relationships = [
            relationship
            for relationship in getattr(store, "_graph_relationships", [])
            if isinstance(relationship, dict)
            and (subject is None or str(relationship.get("subject")) == subject)
            and (predicate is None or str(relationship.get("predicate")) == predicate)
            and _record_allowed(relationship, owner_id, effective_project_id)
            and (include_superseded or not relationship.get("superseded_by"))
        ]
    return {"status": "ok", "results": relationships}


def profile_get(
    subject: str = "user",
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
    source: str | None = None,
    predicate: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    confidence: str | None = None,
    status: str | None = None,
    source_quality: str | None = None,
    save_intent: str | None = None,
    save_intent_source: str | None = None,
    freshness_from: str | None = None,
    freshness_to: str | None = None,
) -> dict[str, Any]:
    facts = fact_search(
        subject=subject,
        predicate=predicate,
        owner_id=owner_id,
        project_id=project_id,
        source=source,
        date_from=date_from,
        date_to=date_to,
        confidence=confidence,
        status=status,
        source_quality=source_quality,
        save_intent=save_intent,
        save_intent_source=save_intent_source,
        freshness_from=freshness_from,
        freshness_to=freshness_to,
    )["results"]
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_READER
    )
    summary = _profile_summary(
        subject=subject,
        facts=facts,
        owner_id=owner_id,
        project_id=effective_project_id,
        filters={
            "predicate": predicate,
            "source": source,
            "date_from": date_from,
            "date_to": date_to,
            "confidence": confidence,
            "status": status or "active",
            "source_quality": source_quality,
            "save_intent": save_intent,
            "save_intent_source": save_intent_source,
            "freshness_from": freshness_from,
            "freshness_to": freshness_to,
        },
    )
    include_non_profile_facts = predicate is not None or source_quality is not None
    return {
        "status": "ok",
        "subject": subject,
        "summary": summary,
        "facts": facts,
        "profile_facts": _profile_projection_facts(
            facts, include_non_profile_facts=include_non_profile_facts
        ),
    }


def fact_supersede(
    fact_id: str,
    superseded_by: str,
    *,
    owner_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    effective_project_id = _resolve_project(
        owner_id=owner_id, project_id=project_id, required_role=PROJECT_ROLE_WRITER
    )
    existing = fact_search(
        include_superseded=True, owner_id=owner_id, project_id=effective_project_id
    )["results"]
    if not any(fact.get("id") == fact_id for fact in existing):
        return {"status": "not_found", "id": fact_id, "superseded_by": superseded_by}
    store = _runtime().metadata_store
    if hasattr(store, "supersede_fact"):
        updated = store.supersede_fact(fact_id, superseded_by, project_id=effective_project_id)
    else:
        updated = False
        for fact in getattr(store, "_facts", []):
            if (
                isinstance(fact, dict)
                and fact.get("id") == fact_id
                and _fact_project_matches(fact, effective_project_id)
            ):
                now = _utc_now_iso()
                fact["superseded_by"] = superseded_by
                fact["superseded_at"] = now
                fact["updated_at"] = now
                updated = True
    _record_audit_event(
        "fact.superseded",
        owner_id=owner_id,
        project_id=effective_project_id,
        fact_id=fact_id,
        outcome="ok" if updated else "not_found",
        reason_code=None if updated else "fact_not_found",
        metadata={"superseded_by": superseded_by},
    )
    return {
        "status": "ok" if updated else "not_found",
        "id": fact_id,
        "superseded_by": superseded_by,
    }


def _record_allowed(record: dict[str, Any], owner_id: str | None, project_id: str | None) -> bool:
    if owner_id is not None and record.get("owner_id") != owner_id:
        return False
    return _fact_project_matches(record, project_id)


def project_list(*, owner_id: str | None = None) -> dict[str, Any]:
    store = _runtime().metadata_store
    if hasattr(store, "ensure_default_project"):
        store.ensure_default_project(owner_id)
    if hasattr(store, "list_projects"):
        return {"status": "ok", "results": store.list_projects(user_id=owner_id)}
    return {"status": "ok", "results": [_fallback_project(owner_id)]}


def project_default_get(*, owner_id: str | None = None) -> dict[str, Any]:
    store = _runtime().metadata_store
    if hasattr(store, "ensure_default_project"):
        project = _normalize_project_record(
            store.ensure_default_project(owner_id), owner_id=owner_id
        )
    else:
        project = _fallback_project(owner_id)
    return {"status": "ok", "project": project}


def project_get(project_id: str, *, owner_id: str | None = None) -> dict[str, Any]:
    project = _validate_project_id(project_id)
    _resolve_project(owner_id=owner_id, project_id=project, required_role=PROJECT_ROLE_READER)
    visible = project_list(owner_id=owner_id)["results"]
    for candidate in visible:
        if isinstance(candidate, dict) and candidate.get("id") == project:
            return {"status": "ok", "project": candidate}
    return {"status": "not_found", "id": project}


def _fallback_project(owner_id: str | None) -> dict[str, Any]:
    project_id = _default_project_id(owner_id) if owner_id is not None else LOCAL_DEFAULT_PROJECT_ID
    return {
        "id": project_id,
        "owner_id": owner_id,
        "name": "Private Default" if owner_id is not None else "Local Default",
        "description": None,
        "is_default": True,
        "created_at": None,
        "updated_at": None,
        "archived_at": None,
        "role": "admin",
    }


def _normalize_project_record(project: Any, *, owner_id: str | None) -> dict[str, Any]:
    if isinstance(project, dict):
        normalized = dict(project)
        normalized.setdefault("role", "admin")
        return normalized
    project_id = str(project)
    return {
        **_fallback_project(owner_id),
        "id": _validate_project_id(project_id),
    }


def authenticate_bearer_token(token: str) -> str | None:
    context = authenticate_bearer_token_context(token)
    return str(context["owner_id"]) if context is not None else None


def authenticate_bearer_token_context(token: str) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if hasattr(store, "auth_context_for_token"):
        context = store.auth_context_for_token(token)
        if context is not None:
            return context
    if hasattr(store, "owner_for_token"):
        owner_id = store.owner_for_token(token)
        if owner_id is not None:
            return {
                "owner_id": str(owner_id),
                "token_id": None,
                "scopes": ["memory:read", "memory:write"],
            }
    auth_tokens = getattr(store, "auth_tokens", None)
    if isinstance(auth_tokens, dict):
        owner_id = auth_tokens.get(token)
        if owner_id is not None:
            return {
                "owner_id": str(owner_id),
                "token_id": None,
                "scopes": ["memory:read", "memory:write"],
            }
    return None


def find_or_create_oauth_identity(
    *,
    provider: str,
    provider_subject: str,
    user_id: str | None = None,
    username: str | None = None,
    email: str | None = None,
    display_name: str | None = None,
) -> dict[str, object]:
    store = _runtime().metadata_store
    if not hasattr(store, "find_or_create_oauth_identity"):
        raise NotImplementedError("metadata store does not support oauth identities")
    return store.find_or_create_oauth_identity(
        provider=provider,
        provider_subject=provider_subject,
        user_id=user_id,
        username=username,
        email=email,
        display_name=display_name,
    )


def create_web_session(
    *,
    session_id_hash: str,
    user_id: str,
    csrf_token_hash: str,
    expires_at: str,
) -> dict[str, object]:
    store = _runtime().metadata_store
    if not hasattr(store, "create_web_session"):
        raise NotImplementedError("metadata store does not support web sessions")
    return store.create_web_session(
        session_id_hash=session_id_hash,
        user_id=user_id,
        csrf_token_hash=csrf_token_hash,
        expires_at=expires_at,
    )


def web_session_for_hash(session_id_hash: str) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if not hasattr(store, "web_session_for_hash"):
        return None
    return store.web_session_for_hash(session_id_hash)


def revoke_web_session(session_id_hash: str) -> bool:
    store = _runtime().metadata_store
    if not hasattr(store, "revoke_web_session"):
        return False
    return bool(store.revoke_web_session(session_id_hash))


def create_auth_token(
    *,
    owner_id: str,
    token: str,
    token_display_name: str | None = None,
    expires_at: str | None = None,
    scopes: list[str] | None = None,
) -> dict[str, object]:
    store = _runtime().metadata_store
    if not hasattr(store, "create_auth_token"):
        raise NotImplementedError("metadata store does not support auth tokens")
    result = store.create_auth_token(
        owner_id=owner_id,
        token=token,
        token_display_name=token_display_name,
        expires_at=expires_at,
        scopes=scopes,
    )
    result_scopes = result.get("scopes") if isinstance(result, dict) else []
    _record_audit_event(
        "auth.token_created",
        owner_id=owner_id,
        outcome="ok",
        metadata={
            "token_id": result.get("token_id") if isinstance(result, dict) else None,
            "scope_count": len(result_scopes) if isinstance(result_scopes, list) else 0,
            "expires": result.get("expires_at") is not None if isinstance(result, dict) else False,
        },
    )
    return result


def revoke_auth_token(token_id: str) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if not hasattr(store, "revoke_auth_token"):
        return None
    result = store.revoke_auth_token(token_id)
    _record_audit_event(
        "auth.token_revoked",
        owner_id=str(result["owner_id"])
        if isinstance(result, dict) and result.get("owner_id")
        else None,
        outcome="ok" if result is not None else "not_found",
        reason_code=None if result is not None else "token_not_found",
        metadata={"token_id": token_id},
    )
    return result


def create_oauth_client(
    *,
    client_id: str,
    client_name: str,
    redirect_uris: list[str],
    expires_at: str,
    max_active_clients: int,
) -> dict[str, object]:
    store = _runtime().metadata_store
    if not hasattr(store, "create_oauth_client"):
        raise NotImplementedError("metadata store does not support oauth clients")
    return store.create_oauth_client(
        client_id=client_id,
        client_name=client_name,
        redirect_uris=redirect_uris,
        expires_at=expires_at,
        max_active_clients=max_active_clients,
    )


def oauth_client(client_id: str) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if not hasattr(store, "oauth_client"):
        return None
    return store.oauth_client(client_id)


def create_oauth_authorization_code(**kwargs: object) -> None:
    store = _runtime().metadata_store
    if not hasattr(store, "create_oauth_authorization_code"):
        raise NotImplementedError("metadata store does not support oauth authorization codes")
    store.create_oauth_authorization_code(**kwargs)


def create_oauth_provider_state(**kwargs: object) -> None:
    store = _runtime().metadata_store
    if not hasattr(store, "create_oauth_provider_state"):
        raise NotImplementedError("metadata store does not support oauth provider states")
    store.create_oauth_provider_state(**kwargs)


def consume_oauth_provider_state(**kwargs: object) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if not hasattr(store, "consume_oauth_provider_state"):
        raise NotImplementedError("metadata store does not support oauth provider states")
    return store.consume_oauth_provider_state(**kwargs)


def consume_oauth_authorization_code(
    code: str,
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if not hasattr(store, "consume_oauth_authorization_code"):
        raise NotImplementedError("metadata store does not support oauth authorization codes")
    return store.consume_oauth_authorization_code(
        code,
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
    )


def create_oauth_refresh_token(
    *,
    refresh_token: str,
    token_family_id: str,
    client_id: str,
    owner_id: str,
    scopes: list[str],
    resource: str,
    access_token_id: str | None,
    expires_at: str,
) -> dict[str, object]:
    store = _runtime().metadata_store
    if not hasattr(store, "create_oauth_refresh_token"):
        raise NotImplementedError("metadata store does not support oauth refresh tokens")
    return store.create_oauth_refresh_token(
        refresh_token=refresh_token,
        token_family_id=token_family_id,
        client_id=client_id,
        owner_id=owner_id,
        scopes=scopes,
        resource=resource,
        access_token_id=access_token_id,
        expires_at=expires_at,
    )


def oauth_refresh_token(refresh_token: str) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if not hasattr(store, "oauth_refresh_token"):
        return None
    return store.oauth_refresh_token(refresh_token)


def consume_oauth_refresh_token(refresh_token: str) -> dict[str, object] | None:
    store = _runtime().metadata_store
    if not hasattr(store, "consume_oauth_refresh_token"):
        return None
    return store.consume_oauth_refresh_token(refresh_token)


def revoke_oauth_refresh_token(refresh_token: str) -> bool:
    store = _runtime().metadata_store
    if not hasattr(store, "revoke_oauth_refresh_token"):
        return False
    return bool(store.revoke_oauth_refresh_token(refresh_token))


def revoke_oauth_refresh_token_family(token_family_id: str) -> bool:
    store = _runtime().metadata_store
    if not hasattr(store, "revoke_oauth_refresh_token_family"):
        return False
    return bool(store.revoke_oauth_refresh_token_family(token_family_id))


def revoke_oauth_authorization_for_access_token(access_token: str) -> bool:
    store = _runtime().metadata_store
    if not hasattr(store, "revoke_oauth_authorization_for_access_token"):
        return False
    return bool(store.revoke_oauth_authorization_for_access_token(access_token))


def _fact_answer_text(
    question: str,
    facts: list[dict[str, Any]],
    *,
    conflict: bool,
) -> str:
    _ = question
    objects = [
        str(fact.get(FactField.OBJECT_NORMALIZED.value) or fact.get(FactField.OBJECT.value, ""))
        for fact in facts
    ]
    if conflict:
        return "Stored facts disagree: " + "; ".join(objects)
    if len(objects) > 1:
        return "; ".join(objects)
    return objects[0]


def _profile_summary(
    *,
    subject: str,
    facts: list[dict[str, Any]],
    owner_id: str | None,
    project_id: str | None,
    filters: dict[str, Any],
) -> dict[str, Any]:
    include_non_profile_facts = any(
        filters.get(key) is not None for key in ("predicate", "source_quality")
    )
    active_facts = _profile_projection_facts(
        facts, include_non_profile_facts=include_non_profile_facts
    )
    freshest_at = _freshest_fact_timestamp(active_facts)
    source_quality_counts = _count_values(active_facts, FactField.SOURCE_QUALITY.value)
    confidence_counts = _count_values(active_facts, FactField.CONFIDENCE.value)
    text = _profile_summary_text(active_facts)
    summary = GeneratedSummary(
        id=_generated_summary_id(
            summary_type="profile",
            target_id=subject,
            project_id=project_id,
            filters=filters,
        ),
        type=SummaryType.PROFILE,
        target_id=subject,
        project_id=project_id,
        owner_id=owner_id,
        text=text,
        basis=SummaryBasis.ACTIVE_FACTS,
        provenance_status=SummaryProvenanceStatus.FACT_IDS,
        fact_count=len(facts),
        active_fact_count=len(active_facts),
        freshest_at=freshest_at,
        source_quality_counts=source_quality_counts,
        confidence_counts=confidence_counts,
        filters={key: str(value) for key, value in filters.items() if value is not None},
        provenance=[
            GeneratedSummaryProvenance(
                fact_id=_optional_string(fact.get(FactField.ID.value)),
                predicate=_optional_string(fact.get(FactField.PREDICATE.value)),
                source_conversation_id=_optional_string(
                    fact.get(FactField.SOURCE_CONVERSATION_ID.value)
                ),
                source_message_indexes=_source_message_indexes(fact),
                last_confirmed_at=_optional_string(fact.get(FactField.LAST_CONFIRMED_AT.value)),
            )
            for fact in active_facts
        ],
        generated_at=_utc_now_iso(),
    )
    payload = summary.model_dump(mode="json")
    _store_generated_summary(payload)
    return payload


def _attach_generated_summaries(
    conversation: dict[str, Any], *, owner_id: str | None, project_id: str | None
) -> None:
    conversation_summary = _conversation_summary(
        conversation, owner_id=owner_id, project_id=project_id
    )
    _store_generated_summary(conversation_summary)
    metadata = _ensure_metadata(conversation)
    metadata["generated_summary"] = {
        "id": conversation_summary["id"],
        "type": conversation_summary["type"],
        "text": conversation_summary["text"],
        "basis": conversation_summary["basis"],
        "provenance_status": conversation_summary["provenance_status"],
        "generated_at": conversation_summary["generated_at"],
    }

    topic_summary_ids: list[str] = []
    for topic in _conversation_topics(conversation):
        topic_summary = _topic_summary(
            topic,
            conversation,
            conversation_summary=conversation_summary,
            owner_id=owner_id,
            project_id=project_id,
        )
        _store_generated_summary(topic_summary)
        topic_summary_ids.append(str(topic_summary["id"]))
    metadata["generated_topic_summary_ids"] = topic_summary_ids

    project_summary = _project_summary(
        conversation,
        conversation_summary=conversation_summary,
        owner_id=owner_id,
        project_id=project_id,
    )
    _store_generated_summary(project_summary)
    metadata["generated_project_summary_id"] = project_summary["id"]


def _conversation_summary(
    conversation: dict[str, Any], *, owner_id: str | None, project_id: str | None
) -> dict[str, Any]:
    conversation_id = str(conversation.get("id", ""))
    message_indexes = _message_indexes(conversation)
    text = _conversation_summary_text(conversation)
    summary = GeneratedSummary(
        id=_generated_summary_id(
            summary_type=SummaryType.CONVERSATION,
            target_id=conversation_id,
            project_id=project_id,
            filters={},
        ),
        type=SummaryType.CONVERSATION,
        target_id=conversation_id,
        project_id=project_id,
        owner_id=owner_id,
        text=text,
        basis=SummaryBasis.CONVERSATION_MESSAGES,
        provenance_status=SummaryProvenanceStatus.CONVERSATION_IDS,
        filters={},
        provenance=[
            GeneratedSummaryProvenance(
                conversation_id=conversation_id,
                source=_optional_string(conversation.get("source")),
                title=_optional_string(conversation.get("title")),
                source_conversation_id=conversation_id,
                source_message_indexes=message_indexes,
            )
        ],
        generated_at=_utc_now_iso(),
    )
    return summary.model_dump(mode="json")


def _topic_summary(
    topic: str,
    conversation: dict[str, Any],
    *,
    conversation_summary: dict[str, Any],
    owner_id: str | None,
    project_id: str | None,
) -> dict[str, Any]:
    conversation_id = str(conversation.get("id", ""))
    summary = GeneratedSummary(
        id=_generated_summary_id(
            summary_type=SummaryType.TOPIC,
            target_id=topic,
            project_id=project_id,
            filters={"conversation_id": conversation_id},
        ),
        type=SummaryType.TOPIC,
        target_id=topic,
        project_id=project_id,
        owner_id=owner_id,
        text=f"{topic}: {conversation_summary['text']}",
        basis=SummaryBasis.TOPIC_CONVERSATIONS,
        provenance_status=SummaryProvenanceStatus.CONVERSATION_IDS,
        filters={"topic": topic, "conversation_id": conversation_id},
        provenance=[
            GeneratedSummaryProvenance(
                conversation_id=conversation_id,
                source=_optional_string(conversation.get("source")),
                title=_optional_string(conversation.get("title")),
                source_conversation_id=conversation_id,
                source_message_indexes=_message_indexes(conversation),
            )
        ],
        generated_at=_utc_now_iso(),
    )
    return summary.model_dump(mode="json")


def _project_summary(
    conversation: dict[str, Any],
    *,
    conversation_summary: dict[str, Any],
    owner_id: str | None,
    project_id: str | None,
) -> dict[str, Any]:
    target_id = project_id or LOCAL_DEFAULT_PROJECT_ID
    conversation_id = str(conversation.get("id", ""))
    summary = GeneratedSummary(
        id=_generated_summary_id(
            summary_type=SummaryType.PROJECT,
            target_id=target_id,
            project_id=project_id,
            filters={"conversation_id": conversation_id},
        ),
        type=SummaryType.PROJECT,
        target_id=target_id,
        project_id=project_id,
        owner_id=owner_id,
        text=f"{target_id}: {conversation_summary['text']}",
        basis=SummaryBasis.PROJECT_CONVERSATIONS,
        provenance_status=SummaryProvenanceStatus.CONVERSATION_IDS,
        filters={"conversation_id": conversation_id},
        provenance=[
            GeneratedSummaryProvenance(
                conversation_id=conversation_id,
                source=_optional_string(conversation.get("source")),
                title=_optional_string(conversation.get("title")),
                source_conversation_id=conversation_id,
                source_message_indexes=_message_indexes(conversation),
            )
        ],
        generated_at=_utc_now_iso(),
    )
    return summary.model_dump(mode="json")


def _conversation_summary_text(conversation: dict[str, Any]) -> str:
    subject = _conversation_summary_subject(conversation)
    snippets: list[str] = []
    messages = conversation.get("messages", [])
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role", "")).strip() or "message"
            text = _compact_summary_text(str(message.get("text", "")))
            if text:
                snippets.append(f"{role}: {text}")
            if len(snippets) >= 3:
                break
    body = "; ".join(snippets) if snippets else "No message text was available."
    return _truncate_summary_text(f"{subject}: {body}")


def _conversation_summary_subject(conversation: dict[str, Any]) -> str:
    title = str(conversation.get("title") or "").strip()
    if title:
        return title
    topics = _conversation_topics(conversation)
    if topics:
        return "Conversation about " + ", ".join(topics[:4])
    source = str(conversation.get("source") or "conversation").strip()
    return f"{source} conversation"


def _compact_summary_text(text: str) -> str:
    value = " ".join(text.strip().split())
    if not value:
        return ""
    sentence = re.split(r"(?<=[.!?])\s+", value, maxsplit=1)[0]
    return _truncate_summary_text(sentence, limit=220)


def _truncate_summary_text(text: str, *, limit: int = 600) -> str:
    value = " ".join(text.strip().split())
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "..."


def _conversation_topics(conversation: dict[str, Any]) -> list[str]:
    metadata = conversation.get("metadata", {})
    topics = metadata.get("topics") if isinstance(metadata, dict) else None
    if not isinstance(topics, list):
        return []
    return _unique_strings([str(topic) for topic in topics if isinstance(topic, str)])


def _message_indexes(conversation: dict[str, Any]) -> list[int]:
    messages = conversation.get("messages", [])
    if not isinstance(messages, list):
        return []
    return list(range(len(messages)))


def _ensure_metadata(conversation: dict[str, Any]) -> dict[str, Any]:
    metadata = conversation.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        conversation["metadata"] = metadata
    return metadata


def _with_generated_summary_metadata(conversation: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(conversation, dict):
        return conversation
    enriched = dict(conversation)
    metadata = dict(enriched.get("metadata", {}))
    if not isinstance(metadata.get("generated_summary"), dict):
        summary = _get_conversation_summary(enriched)
        if isinstance(summary, dict):
            metadata["generated_summary"] = {
                "id": summary["id"],
                "type": summary["type"],
                "text": summary["text"],
                "basis": summary["basis"],
                "provenance_status": summary["provenance_status"],
                "generated_at": summary["generated_at"],
            }
    enriched["metadata"] = metadata
    return enriched


def _get_conversation_summary(conversation: dict[str, Any]) -> dict[str, Any] | None:
    metadata = conversation.get("metadata", {})
    summary_id = None
    if isinstance(metadata, dict):
        generated = metadata.get("generated_summary")
        if isinstance(generated, dict) and isinstance(generated.get("id"), str):
            summary_id = generated["id"]
    if summary_id is None:
        summary_id = _generated_summary_id(
            summary_type=SummaryType.CONVERSATION,
            target_id=str(conversation.get("id", "")),
            project_id=_project_id_from_conversation(conversation),
            filters={},
        )
    store = _runtime().metadata_store
    if hasattr(store, "get_generated_summary"):
        return store.get_generated_summary(summary_id)
    summaries = getattr(store, "_generated_summaries", {})
    if isinstance(summaries, dict):
        summary = summaries.get(summary_id)
        return summary if isinstance(summary, dict) else None
    return None


def _profile_summary_text(facts: list[dict[str, Any]]) -> str:
    if not facts:
        return _PROFILE_SUMMARY_EMPTY_TEXT
    summary_lines = _unique_profile_summary_lines(facts)
    if not summary_lines:
        return _PROFILE_SUMMARY_EMPTY_TEXT
    displayed = summary_lines[:_PROFILE_SUMMARY_FACT_LIMIT]
    lines = [f"{line.predicate}: {line.value}" for line in displayed]
    remaining = len(summary_lines) - len(displayed)
    if remaining > 0:
        lines.append(f"{remaining} more active fact(s).")
    return "; ".join(lines)


def _canonical_profile_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_values: set[tuple[str, str, str]] = set()
    canonical: list[dict[str, Any]] = []
    ordered = sorted(facts, key=_fact_recency_key, reverse=True)
    for fact in ordered:
        subject = _canonical_fact_component(fact.get(FactField.SUBJECT.value, ""))
        predicate = _canonical_fact_component(fact.get(FactField.PREDICATE.value, ""))
        value = _canonical_fact_component(_profile_summary_fact_value(fact))
        value_key = (subject, predicate, value)
        if value_key in seen_values:
            continue
        seen_values.add(value_key)
        canonical.append(fact)
    return canonical


def _profile_projection_facts(
    facts: list[dict[str, Any]], *, include_non_profile_facts: bool
) -> list[dict[str, Any]]:
    active_facts = [
        fact for fact in facts if not fact.get(FactField.SUPERSEDED_BY.value)
    ]
    if not include_non_profile_facts:
        active_facts = [fact for fact in active_facts if _is_profile_fact(fact)]
    return _canonical_profile_facts(active_facts)


def _is_profile_fact(fact: dict[str, Any]) -> bool:
    source_quality = str(
        fact.get(FactField.SOURCE_QUALITY.value) or _source_quality_for_fact(fact)
    )
    return source_quality in {"direct_user_statement", "corrected_by_user"}


def _canonical_fact_component(value: Any) -> str:
    return " ".join(str(value).strip().split()).casefold()


def _fact_recency_key(fact: dict[str, Any]) -> str:
    return str(
        fact.get(FactField.STORED_AT.value)
        or fact.get(FactField.LAST_CONFIRMED_AT.value)
        or fact.get(FactField.UPDATED_AT.value)
        or fact.get(FactField.CREATED_AT.value)
        or ""
    )


def _unique_profile_summary_lines(facts: list[dict[str, Any]]) -> list[_ProfileSummaryLine]:
    lines: list[_ProfileSummaryLine] = []
    seen: set[tuple[str, str]] = set()
    for fact in facts:
        predicate = str(
            fact.get(
                FactField.PREDICATE.value,
                _PROFILE_SUMMARY_FALLBACK_PREDICATE,
            )
        )
        value = _profile_summary_fact_value(fact)
        if not value:
            continue
        key = (
            _canonical_fact_component(predicate),
            _canonical_fact_component(value),
        )
        if key in seen:
            continue
        seen.add(key)
        lines.append(_ProfileSummaryLine(predicate=predicate, value=value))
    return lines


def _profile_summary_fact_value(fact: dict[str, Any]) -> str:
    return str(
        fact.get(FactField.OBJECT_NORMALIZED.value) or fact.get(FactField.OBJECT.value, "")
    ).strip()


def _freshest_fact_timestamp(facts: list[dict[str, Any]]) -> str | None:
    timestamps = [
        str(
            fact.get(FactField.STORED_AT.value)
            or fact.get(FactField.LAST_CONFIRMED_AT.value)
            or fact.get(FactField.UPDATED_AT.value)
            or fact.get(FactField.CREATED_AT.value)
        )
        for fact in facts
        if (
            fact.get(FactField.STORED_AT.value)
            or fact.get(FactField.LAST_CONFIRMED_AT.value)
            or fact.get(FactField.UPDATED_AT.value)
            or fact.get(FactField.CREATED_AT.value)
        )
    ]
    return max(timestamps) if timestamps else None


def _count_values(facts: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for fact in facts:
        value = fact.get(key)
        if value is None:
            continue
        text = str(value)
        counts[text] = counts.get(text, 0) + 1
    return counts


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _source_message_indexes(fact: dict[str, Any]) -> list[int]:
    indexes = fact.get(FactField.SOURCE_MESSAGE_INDEXES.value, [])
    if not isinstance(indexes, list):
        return []
    parsed: list[int] = []
    for index in indexes:
        try:
            parsed.append(int(index))
        except TypeError, ValueError:
            continue
    return parsed


def _generated_summary_id(
    *,
    summary_type: str,
    target_id: str,
    project_id: str | None,
    filters: dict[str, Any],
) -> str:
    material = json_dumps(
        {
            "type": summary_type,
            "target_id": target_id,
            "project_id": project_id,
            "filters": {key: filters[key] for key in sorted(filters) if filters[key] is not None},
        }
    )
    return f"summary:{hashlib.sha256(material.encode('utf-8')).hexdigest()[:32]}"


def _store_generated_summary(summary: dict[str, Any]) -> None:
    store = _runtime().metadata_store
    if hasattr(store, "upsert_generated_summary"):
        store.upsert_generated_summary(summary)
        return
    summaries = getattr(store, "_generated_summaries", {})
    if not isinstance(summaries, dict):
        summaries = {}
    summaries[str(summary["id"])] = dict(summary)
    setattr(store, "_generated_summaries", summaries)


def _public_fact(
    fact: dict[str, Any],
    *,
    source_conversations: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    public = dict(fact)
    computed_source_quality = _source_quality_for_fact(public)
    if (
        not public.get(FactField.SOURCE_QUALITY.value)
        or computed_source_quality == "corrected_by_user"
    ):
        public[FactField.SOURCE_QUALITY.value] = computed_source_quality
    if (
        not public.get(FactField.CONFIDENCE_REASON.value)
        or computed_source_quality == "corrected_by_user"
    ):
        public[FactField.CONFIDENCE_REASON.value] = _confidence_reason_for_fact(public)
    if not public.get(FactField.LAST_CONFIRMED_AT.value):
        public[FactField.LAST_CONFIRMED_AT.value] = public.get(
            FactField.UPDATED_AT.value
        ) or public.get(FactField.CREATED_AT.value)
    if not public.get(FactField.OBJECT_RAW.value):
        public[FactField.OBJECT_RAW.value] = public.get(FactField.OBJECT.value)
    if not public.get(FactField.OBJECT_NORMALIZED.value):
        public[FactField.OBJECT_NORMALIZED.value] = _normalized_fact_object(public)
    public.update(extraction_public_fields(public.get(FactField.QUALIFIERS.value)))
    public.update(_fact_save_intent_fields(public))
    public.update(
        temporal_fact_source_metadata(
            public,
            _source_conversation_for_fact(
                public, source_conversations=source_conversations
            ),
        )
    )
    public.setdefault(FactField.SUPERSEDED_AT.value, None)
    return public


def _source_conversation_for_fact(
    fact: dict[str, Any],
    *,
    source_conversations: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    conversation_id = fact.get(FactField.SOURCE_CONVERSATION_ID.value)
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return None
    if source_conversations is not None:
        conversation = source_conversations.get(conversation_id)
        return conversation if isinstance(conversation, dict) else None
    conversation = _runtime().metadata_store.get(conversation_id)
    return conversation if isinstance(conversation, dict) else None


def _source_conversations_for_facts(
    facts: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    conversation_ids = _unique_strings(
        [
            str(fact.get(FactField.SOURCE_CONVERSATION_ID.value, "")).strip()
            for fact in facts
            if isinstance(fact, Mapping)
            and str(fact.get(FactField.SOURCE_CONVERSATION_ID.value, "")).strip()
        ]
    )
    if not conversation_ids:
        return {}
    store = _runtime().metadata_store
    hydrated: dict[str, dict[str, Any]] = {}
    if hasattr(store, "get_many"):
        for offset in range(0, len(conversation_ids), _FACT_SOURCE_HYDRATION_BATCH_SIZE):
            batch = conversation_ids[offset : offset + _FACT_SOURCE_HYDRATION_BATCH_SIZE]
            rows = store.get_many(batch)
            if not isinstance(rows, Mapping):
                continue
            hydrated.update(
                {
                    str(memory_id): conversation
                    for memory_id, conversation in rows.items()
                    if isinstance(conversation, dict)
                }
            )
        return hydrated
    for conversation_id in conversation_ids:
        conversation = store.get(conversation_id)
        if isinstance(conversation, dict):
            hydrated[conversation_id] = conversation
    return hydrated


def _source_quality_for_fact(fact: dict[str, Any]) -> str:
    qualifiers = fact.get(FactField.QUALIFIERS.value)
    extraction = (
        qualifiers.get(_FactQualifierKey.EXTRACTION.value)
        if isinstance(qualifiers, dict)
        else None
    )
    assertion_type = (
        extraction.get(FactField.ASSERTION_TYPE.value)
        if isinstance(extraction, dict)
        else None
    )
    source_role = (
        extraction.get(FactField.SOURCE_ROLE.value)
        if isinstance(extraction, dict)
        else qualifiers.get(_FactQualifierKey.SOURCE_ROLE.value)
        if isinstance(qualifiers, dict)
        else None
    )
    if (
        isinstance(qualifiers, dict)
        and qualifiers.get(_FactQualifierKey.CORRECTS.value)
        and source_role != _FactSourceRole.ASSISTANT.value
    ):
        return "corrected_by_user"
    if fact.get(FactField.PREDICATE.value) == "recurring_topic":
        return "inferred_from_conversation"
    if assertion_type == "quoted":
        return "quoted_statement"
    if assertion_type == "uncertain":
        return "uncertain_statement"
    if source_role == _FactSourceRole.ASSISTANT.value:
        return "assistant_statement"
    return "direct_user_statement"


def _confidence_reason_for_fact(fact: dict[str, Any]) -> str:
    source_quality = str(fact.get(FactField.SOURCE_QUALITY.value) or _source_quality_for_fact(fact))
    if _fact_qualifier_value(fact, _FactQualifierKey.SAVE_INTENT.value) == "client_auto_save":
        return "Extracted from client auto-save memory, so confidence is reduced."
    if source_quality == "corrected_by_user":
        return "Extracted from a direct user correction."
    if source_quality == "direct_user_statement":
        return "Extracted from a direct user statement."
    if source_quality == "assistant_statement":
        return "Extracted from an assistant statement."
    if source_quality == "inferred_from_conversation":
        return "Inferred from recurring conversation topics."
    return "Extracted from stored conversation context."


def _confidence_reason_for_facts(facts: list[dict[str, Any]], basis: str) -> str:
    if basis == _AskAnswerBasis.CONFLICT.value:
        return "Multiple latest facts match the question at the same timestamp but disagree."
    if not facts:
        return "No matching facts were used."
    reasons = _unique_strings([str(fact.get("confidence_reason", "")) for fact in facts])
    return "; ".join(reasons) if reasons else "Matching normalized facts were used."


def _normalized_fact_object(fact: dict[str, Any]) -> str:
    normalized, _ = _normalize_fact_object(
        predicate=str(fact.get(FactField.PREDICATE.value, "")),
        object_value=str(fact.get(FactField.OBJECT.value, "")),
    )
    return normalized


def _normalize_fact_object(*, predicate: str, object_value: str) -> tuple[str, dict[str, Any]]:
    normalized = " ".join(object_value.strip().split())
    normalization: dict[str, Any] = {}

    normalized, spelling_corrections = _apply_common_spelling_corrections(normalized)
    if spelling_corrections:
        normalization["spelling_corrections"] = spelling_corrections

    normalized, date_qualifier = _normalize_fact_date(normalized)
    if date_qualifier:
        normalization["date"] = date_qualifier

    if _is_name_like_fact(predicate):
        cased = _title_case_name(normalized)
        if cased != normalized:
            normalization["casing"] = {
                "strategy": "title_case_name",
                "raw": normalized,
                "normalized": cased,
            }
            normalized = cased

    if normalization:
        normalization["object_raw"] = object_value
        normalization["object_normalized"] = normalized
    return normalized, normalization


def _apply_common_spelling_corrections(value: str) -> tuple[str, list[dict[str, str]]]:
    normalized = value
    corrections: list[dict[str, str]] = []
    for misspelled, corrected in _COMMON_FACT_SPELLING_CORRECTIONS.items():
        pattern = re.compile(rf"\b{misspelled}\b", re.IGNORECASE)
        if not pattern.search(normalized):
            continue
        normalized = pattern.sub(corrected, normalized)
        corrections.append({"raw": misspelled, "normalized": corrected})
    return normalized, corrections


def _normalize_fact_date(value: str) -> tuple[str, dict[str, str] | None]:
    month_pattern = re.compile(
        r"^(?P<month>january|february|march|april|may|june|july|august|september|october|november|december)\s+"
        r"(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<year>\d{4}))?$",
        re.IGNORECASE,
    )
    month_match = month_pattern.match(value)
    if month_match:
        month = _MONTH_NAMES[month_match.group("month").lower()]
        day = int(month_match.group("day"))
        year = month_match.group("year")
        normalized = f"{month} {day}, {year}" if year else f"{month} {day}"
        if normalized != value:
            return normalized, {"raw": value, "normalized": normalized, "precision": "day"}
        return value, {"raw": value, "normalized": normalized, "precision": "day"}

    iso_pattern = re.compile(r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})$")
    iso_match = iso_pattern.match(value)
    if iso_match:
        month_number = int(iso_match.group("month"))
        if 1 <= month_number <= 12:
            month = list(_MONTH_NAMES.values())[month_number - 1]
            normalized = f"{month} {int(iso_match.group('day'))}, {iso_match.group('year')}"
            return normalized, {"raw": value, "normalized": normalized, "precision": "day"}
    return value, None


def _is_name_like_fact(predicate: str) -> bool:
    return predicate in _NAME_LIKE_PREDICATES


def _title_case_name(value: str) -> str:
    return " ".join(part[:1].upper() + part[1:].lower() for part in value.split())


def _fact_evidence(fact: dict[str, Any], *, used_in_answer: bool) -> dict[str, Any]:
    evidence = {
        "type": _FactEvidenceType.FACT.value,
        "fact_id": fact.get(FactField.ID.value),
        FactField.SUBJECT.value: fact.get(FactField.SUBJECT.value),
        FactField.PREDICATE.value: fact.get(FactField.PREDICATE.value),
        FactField.OBJECT_RAW.value: fact.get(
            FactField.OBJECT_RAW.value, fact.get(FactField.OBJECT.value)
        ),
        FactField.OBJECT_NORMALIZED.value: fact.get(
            FactField.OBJECT_NORMALIZED.value, fact.get(FactField.OBJECT.value)
        ),
        FactField.CONFIDENCE.value: fact.get(FactField.CONFIDENCE.value),
        FactField.CONFIDENCE_REASON.value: fact.get(FactField.CONFIDENCE_REASON.value),
        FactField.SOURCE_QUALITY.value: fact.get(FactField.SOURCE_QUALITY.value),
        FactField.SOURCE_CONVERSATION_ID.value: fact.get(FactField.SOURCE_CONVERSATION_ID.value),
        FactField.SOURCE_MESSAGE_INDEXES.value: fact.get(
            FactField.SOURCE_MESSAGE_INDEXES.value, []
        ),
        FactField.CREATED_AT.value: fact.get(FactField.CREATED_AT.value),
        FactField.UPDATED_AT.value: fact.get(FactField.UPDATED_AT.value),
        FactField.LAST_CONFIRMED_AT.value: fact.get(FactField.LAST_CONFIRMED_AT.value),
        FactField.STORED_AT.value: fact.get(FactField.STORED_AT.value),
        FactField.AUTHOR.value: fact.get(FactField.AUTHOR.value),
        FactField.SUPERSEDED_BY.value: fact.get(FactField.SUPERSEDED_BY.value),
        FactField.SUPERSEDED_AT.value: fact.get(FactField.SUPERSEDED_AT.value),
        FactField.DELETED_AT.value: fact.get(FactField.DELETED_AT.value),
        "used_in_answer": used_in_answer,
    }
    evidence.update(extraction_public_fields(fact.get(FactField.QUALIFIERS.value)))
    evidence.update(_fact_save_intent_fields(fact))
    return evidence


def _fact_citation(fact: dict[str, Any]) -> dict[str, Any]:
    citation = {
        "id": fact.get(FactField.SOURCE_CONVERSATION_ID.value),
        "fact_id": fact.get(FactField.ID.value),
        FactField.PREDICATE.value: fact.get(FactField.PREDICATE.value),
        "text": fact.get(FactField.OBJECT_NORMALIZED.value, fact.get(FactField.OBJECT.value)),
        FactField.SOURCE_QUALITY.value: fact.get(FactField.SOURCE_QUALITY.value),
        FactField.CONFIDENCE_REASON.value: fact.get(FactField.CONFIDENCE_REASON.value),
        FactField.LAST_CONFIRMED_AT.value: fact.get(FactField.LAST_CONFIRMED_AT.value),
        FactField.STORED_AT.value: fact.get(FactField.STORED_AT.value),
        FactField.AUTHOR.value: fact.get(FactField.AUTHOR.value),
    }
    citation.update(_fact_save_intent_fields(fact))
    return citation


def _provenance_from_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    source_conversations = _source_conversations_for_facts(facts)
    for fact in facts:
        conversation_id = str(fact.get(FactField.SOURCE_CONVERSATION_ID.value, ""))
        item = grouped.setdefault(
            conversation_id,
            {
                "conversation_id": conversation_id,
                "source": fact.get(FactField.AUTHOR.value),
                "title": None,
                "stored_at": fact.get(FactField.STORED_AT.value),
                "matching_chunks": 0,
                "used_in_answer": True,
                "save_intents": [],
                "save_intent_sources": [],
            },
        )
        conversation = _source_conversation_for_fact(
            fact, source_conversations=source_conversations
        )
        if conversation is not None:
            item["source"] = conversation.get(MemoryField.SOURCE.value)
            item["title"] = conversation.get("title")
            item["stored_at"] = conversation.get(MemoryField.TIMESTAMP.value)
        item["matching_chunks"] += 1
        save_intent = _fact_qualifier_value(fact, _FactQualifierKey.SAVE_INTENT.value)
        if save_intent and save_intent not in item["save_intents"]:
            item["save_intents"].append(save_intent)
        save_intent_source = _fact_qualifier_value(fact, _FactQualifierKey.SAVE_INTENT_SOURCE.value)
        if save_intent_source and save_intent_source not in item["save_intent_sources"]:
            item["save_intent_sources"].append(save_intent_source)
    return list(grouped.values())


def _apply_in_memory_fact_supersession(
    active: list[dict[str, Any]], new_fact: dict[str, Any]
) -> None:
    qualifiers = new_fact.get(FactField.QUALIFIERS.value, {})
    corrects = (
        str(qualifiers.get(_FactQualifierKey.CORRECTS.value, ""))
        if isinstance(qualifiers, dict)
        else ""
    )
    for fact in active:
        if fact.get(FactField.SUBJECT.value) != new_fact.get(FactField.SUBJECT.value) or fact.get(
            FactField.PREDICATE.value
        ) != new_fact.get(FactField.PREDICATE.value):
            continue
        if corrects and corrects.lower() in str(fact.get(FactField.OBJECT.value, "")).lower():
            now = _utc_now_iso()
            fact[FactField.SUPERSEDED_BY.value] = new_fact[FactField.ID.value]
            fact[FactField.SUPERSEDED_AT.value] = now
            fact[FactField.UPDATED_AT.value] = now


def _dedupe_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    output: list[dict[str, Any]] = []
    for fact in facts:
        key = (str(fact["subject"]), str(fact["predicate"]), str(fact["object"]))
        if key not in seen:
            seen.add(key)
            output.append(fact)
    return output


def _owned_item_predicate(object_value: str) -> str:
    _ = object_value
    return _FactPredicate.OWNS_ITEM.value


def _owned_item_qualifiers(object_value: str) -> dict[str, Any]:
    qualifiers: dict[str, Any] = {}
    lowered = object_value.lower()
    for color in ("cherry", "tv yellow", "black", "white", "blue", "red"):
        if color in lowered:
            qualifiers["color"] = color
            break
    return qualifiers


def _clean_fact_object(value: str) -> str:
    return value.strip(" .?!\n\t\"'")


def _clean_profile_name(value: str) -> str:
    return re.split(
        r",\s*(?:save|remember|store|record)(?:\s+(?:it|this))?\b",
        value,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip()


def _normalize_predicate_part(value: str) -> str:
    return "_".join(_query_tokens(value)) or "item"


def _project_subject(conversation: dict[str, Any]) -> str:
    title = str(conversation.get("title") or "").strip()
    return title or "project"


def runtime_health() -> dict[str, Any]:
    runtime = _runtime()
    metadata_health = (
        runtime.metadata_store.health() if hasattr(runtime.metadata_store, "health") else {}
    )
    vector_health = runtime.vector_store.health() if hasattr(runtime.vector_store, "health") else {}
    vector_filter_fields = sorted(_vector_filter_fields(runtime.vector_store))
    return {
        **runtime.health_state,
        "vector_filtering": {
            "pushdown_supported": bool(vector_filter_fields),
            "supported_fields": vector_filter_fields,
            "residual_fallback": "bounded_adaptive_oversampling",
            "max_fallback_candidates": _MAX_FILTER_FALLBACK_CANDIDATES,
        },
        "metadata_health": metadata_health,
        "vector_health": vector_health,
    }


def _embedding_readiness(
    *,
    cfg: HubConfig,
    embedding_provider: EmbeddingProvider,
    live_probe: bool,
) -> dict[str, Any]:
    provider = str(cfg.providers.embeddings)
    health: dict[str, Any] = {
        "provider": provider,
        "model": _active_embedding_model(cfg=cfg, embedding_provider=embedding_provider),
        "dimension": int(embedding_provider.dimension),
        "status": "ok",
        "live_probe": bool(live_probe),
    }
    if not live_probe:
        health["mode"] = "configuration"
        return health
    try:
        vectors = embedding_provider.embed_texts(["ai-memory-hub readiness probe"])
        first_vector = vectors[0] if vectors else []
        if len(vectors) != 1 or len(first_vector) != embedding_provider.dimension:
            health["status"] = "degraded"
            health["error_type"] = "VectorDimensionError"
        else:
            health["mode"] = "live"
    except Exception as exc:
        health["status"] = "degraded"
        health["error_type"] = type(exc).__name__
        health["error"] = redact_secrets(str(exc))
    return health


def _hash_to_vector(text: str, dimensions: int) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values = list(digest)
    while len(values) < dimensions:
        digest = hashlib.sha256(digest).digest()
        values.extend(list(digest))
    return [(values[index] / 255.0) for index in range(dimensions)]


def _validate_metadata_schema(*, metadata_store: Any, supported_versions: Sequence[int]) -> None:
    version = int(getattr(metadata_store, "schema_version", 0))
    if version not in supported_versions:
        supported = ",".join(str(item) for item in supported_versions)
        raise SchemaVersionError(
            f"Incompatible metadata schema version: {version}. Supported versions: [{supported}]"
        )


def _log_startup_policy(*, cfg: HubConfig, requested_vector_provider: str) -> None:
    logger.info(
        "Runtime startup policy",
        extra={
            "event": "runtime_startup_policy",
            "vector_provider": requested_vector_provider,
            "storage_profile": cfg.storage.profile,
            "vector_fallback_allowed": cfg.storage.vector.allow_fallback,
            "dry_run": cfg.storage.dry_run,
        },
    )
    if (
        cfg.storage.vector.allow_fallback
        and requested_vector_provider != VectorProviderName.MEMORY.value
        and requested_vector_provider not in _FALLBACK_POLICY_WARNED
    ):
        logger.warning(
            "storage.vector.allow_fallback=true for persistent vector provider %s; "
            "startup may fall back to in-memory vectors, making vector data non-durable",
            requested_vector_provider,
            extra={
                "event": "vector_fallback_policy_warning",
                "vector_provider": requested_vector_provider,
                "vector_fallback_allowed": True,
                "non_durable_fallback_possible": True,
            },
        )
        _FALLBACK_POLICY_WARNED.add(requested_vector_provider)
    production_warning_key = f"{cfg.storage.profile}:{requested_vector_provider}"
    if (
        cfg.storage.profile == "production"
        and cfg.storage.vector.allow_fallback
        and requested_vector_provider != VectorProviderName.MEMORY.value
        and production_warning_key not in _PRODUCTION_FALLBACK_POLICY_WARNED
    ):
        logger.warning(
            "storage.profile=production with storage.vector.allow_fallback=true for "
            "persistent vector provider %s; set allow_fallback=false to fail fast",
            requested_vector_provider,
            extra={
                "event": "production_vector_fallback_policy_warning",
                "storage_profile": cfg.storage.profile,
                "vector_provider": requested_vector_provider,
                "vector_fallback_allowed": True,
                "recommended_vector_fallback_allowed": False,
            },
        )
        _PRODUCTION_FALLBACK_POLICY_WARNED.add(production_warning_key)


def _embedding_index_metadata(
    *,
    cfg: HubConfig,
    embedding_provider: EmbeddingProvider,
    vector_provider: str,
    vector_store: Any,
    vector_health: dict[str, Any],
) -> dict[str, Any]:
    embedding_provider_name = str(cfg.providers.embeddings)
    embedding_model = _active_embedding_model(cfg=cfg, embedding_provider=embedding_provider)
    embedding_options = _embedding_options(cfg=cfg, embedding_provider_name=embedding_provider_name)
    vector_index = {
        "provider": vector_provider,
        "id": _vector_index_id(
            provider=vector_provider,
            vector_store=vector_store,
            vector_health=vector_health,
        ),
        "distance": _optional_string(vector_health.get("distance") or cfg.storage.vector.distance),
    }
    return {
        "embedding": {
            "provider": embedding_provider_name,
            "model": embedding_model,
            "dimension": int(embedding_provider.dimension),
            "options": embedding_options,
        },
        "vector_index": vector_index,
    }


def _validate_embedding_index_metadata(
    *,
    metadata_store: Any,
    vector_provider: str,
    vector_store: Any,
    vector_health: dict[str, Any],
    embedding_index_metadata: dict[str, Any],
) -> bool:
    if vector_provider == VectorProviderName.MEMORY.value:
        return False
    if not hasattr(metadata_store, "get_runtime_metadata") or not hasattr(
        metadata_store, "set_runtime_metadata"
    ):
        return False
    key = _vector_compatibility_metadata_key(embedding_index_metadata["vector_index"])
    existing = metadata_store.get_runtime_metadata(key)
    if existing == embedding_index_metadata:
        return False
    rows = _vector_row_count(vector_store=vector_store, vector_health=vector_health)
    if existing is not None and rows != 0:
        raise RuntimeError(
            "Embedding index metadata mismatch: persistent vector index was built "
            "with a different embedding provider, model, dimension, or options. "
            "Reindex the vector data or use a separate vector namespace/index."
        )
    metadata_store.set_runtime_metadata(key, embedding_index_metadata)
    return existing is not None


def _active_embedding_model(*, cfg: HubConfig, embedding_provider: EmbeddingProvider) -> str:
    model = getattr(embedding_provider, "embedding_model", None)
    if isinstance(model, str) and model.strip():
        return model.strip()
    if cfg.providers.embeddings == "local":
        return "local-deterministic-hash"
    return str(cfg.providers.embedding_model)


def _embedding_options(*, cfg: HubConfig, embedding_provider_name: str) -> dict[str, Any]:
    if embedding_provider_name == "http":
        return {"base_url": redact_secrets(cfg.embedding_endpoint.base_url)}
    return {}


def _vector_index_id(*, provider: str, vector_store: Any, vector_health: dict[str, Any]) -> str:
    candidates = {
        "provider": provider,
        "db_path": _optional_string(getattr(vector_store, "db_path", None)),
        "table_name": _optional_string(getattr(vector_store, "table_name", None)),
        "collection": _optional_string(
            vector_health.get("collection") or getattr(vector_store, "collection_name", None)
        ),
        "index": _optional_string(
            vector_health.get("index") or getattr(vector_store, "index_name", None)
        ),
        "namespace": _optional_string(
            vector_health.get("namespace") or getattr(vector_store, "namespace", None)
        ),
        "schema": _optional_string(
            vector_health.get("schema") or getattr(vector_store, "schema", None)
        ),
    }
    material = {key: value for key, value in candidates.items() if value}
    return "sha256:" + hashlib.sha256(json_dumps(material).encode("utf-8")).hexdigest()


def _vector_compatibility_metadata_key(vector_index: dict[str, Any]) -> str:
    return _VECTOR_COMPATIBILITY_METADATA_PREFIX + str(vector_index["id"])


def _vector_row_count(*, vector_store: Any, vector_health: dict[str, Any]) -> int | None:
    rows = vector_health.get("rows")
    if rows is None:
        stats = vector_health.get("stats")
        if isinstance(stats, dict):
            rows = stats.get("rows")
    if rows is None and hasattr(vector_store, "get_stats"):
        stats = vector_store.get_stats()
        if isinstance(stats, dict):
            rows = stats.get("rows")
    if rows is None:
        return None
    try:
        return int(rows)
    except TypeError, ValueError:
        return None


def _validate_vector_dimension(*, embedding_dimension: int, vector_store: Any) -> None:
    expected = int(getattr(vector_store, "expected_dimensionality", 0))
    if expected != embedding_dimension:
        raise VectorDimensionError(
            f"Vector store dimensionality mismatch at startup: expected {embedding_dimension}, got {expected}"
        )
