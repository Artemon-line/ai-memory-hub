from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from memory.backend.contracts import ProviderCapabilities, VectorSearchFilters
from memory.backend.errors import ConcurrentAppendError
from memory.backend.metadata_store import IndexChunkField, IndexState, MetadataField
from memory.ingestion import mvp_ingestion
from memory.ingestion import validate as ingestion_validate
from memory.ingestion.mvp_ingestion_agent import MVPIngestionAgent
from memory.ingestion.summary_models import (
    GeneratedSummary,
    SummaryBasis,
    SummaryProvenanceStatus,
    SummaryType,
)
from memory.ingestion.thread_models import (
    HandoffProvenanceKey,
    HandoffProvenanceMetadata,
    SearchResultMode,
    ThreadMetadata,
    ThreadMetadataKey,
)
from memory.observability.metrics import metrics


@pytest.fixture(autouse=True)
def _restore_runtime() -> Iterator[None]:
    original_runtime = mvp_ingestion._RUNTIME
    try:
        yield
    finally:
        mvp_ingestion._RUNTIME = original_runtime


class StubEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[float(len(text)), float(index)] for index, text in enumerate(texts)]


class StubMetadataStore:
    def __init__(self):
        self.by_id: dict[str, dict[str, Any]] = {}
        self.get_calls: list[str] = []
        self.get_many_calls: list[list[str]] = []
        self._generated_summaries: dict[str, dict[str, Any]] = {}
        self.generated_summary_upserts: list[str] = []
        self.append_conflicts_remaining = 0

    def insert(self, conversation_json: dict[str, Any]) -> str:
        memory_id = str(conversation_json["id"])
        self.by_id[memory_id] = conversation_json
        return memory_id

    def append_messages(
        self,
        conversation_json: dict[str, Any],
        new_messages: list[dict[str, Any]],
        *,
        expected_conversation_hash: str | None = None,
    ) -> str:
        _ = new_messages
        if self.append_conflicts_remaining > 0:
            self.append_conflicts_remaining -= 1
            raise ConcurrentAppendError("simulated append race")
        memory_id = str(conversation_json["id"])
        current = self.by_id.get(memory_id)
        current_metadata = current.get("metadata", {}) if isinstance(current, dict) else {}
        if (
            expected_conversation_hash is not None
            and (
                not isinstance(current_metadata, dict)
                or current_metadata.get("conversation_hash")
                != expected_conversation_hash
            )
        ):
            raise ConcurrentAppendError("conversation changed during append")
        return self.insert(conversation_json)

    def is_fully_indexed(self, conversation_id: str) -> bool:
        # For tests, if it's in by_id, consider it indexed
        return conversation_id in self.by_id

    def get(self, memory_id: str):
        self.get_calls.append(memory_id)
        return self.by_id.get(memory_id)

    def get_many(self, ids: list[str]):
        self.get_many_calls.append(list(ids))
        return {id_: self.by_id[id_] for id_ in ids if id_ in self.by_id}

    def get_by_imported_session(
        self, imported_session_identity: str, project_id: str
    ) -> dict[str, Any] | None:
        for conversation in self.by_id.values():
            metadata = conversation.get("metadata", {})
            if (
                isinstance(metadata, dict)
                and metadata.get("imported_session_identity")
                == imported_session_identity
                and metadata.get("project_id") == project_id
            ):
                return conversation
        return None

    def upsert_generated_summary(self, summary: dict[str, Any]) -> None:
        summary_id = str(summary["id"])
        self.generated_summary_upserts.append(summary_id)
        self._generated_summaries[summary_id] = dict(summary)


class StubVectorStore:
    def __init__(self):
        self.rows: list[dict[str, Any]] = []
        self.insert_calls: list[tuple[str, int, bool]] = []
        self.search_limits: list[int] = []
        self.last_filters: VectorSearchFilters | None = None
        self.supports_filters = False

    def insert(self, metadata_id: str, embeddings: list[dict[str, Any]], replace: bool = False) -> None:
        self.insert_calls.append((metadata_id, len(embeddings), replace))
        if replace:
            # Avoid duplicates if re-indexing
            self.rows = [row for row in self.rows if row["memory_id"] != metadata_id]
        for item in embeddings:
            self.rows.append({"memory_id": metadata_id, **item})

    def search(
        self,
        query_vector: list[float],
        top_k: int = 5,
        filters: VectorSearchFilters | None = None,
    ):
        _ = query_vector
        self.search_limits.append(top_k)
        self.last_filters = filters
        rows = self.rows
        if filters is not None:
            rows = [row for row in rows if filters.matches(row)]
        return [
            {
                "memory_id": row["memory_id"],
                "chunk_index": row["chunk_index"],
                "role": row["role"],
                "text": row["text"],
                "score": float(index),
            }
            for index, row in enumerate(rows[:top_k])
        ]

    def capabilities(self) -> ProviderCapabilities:
        if not self.supports_filters:
            return ProviderCapabilities()
        return ProviderCapabilities(
            supports_vector_filtering=True,
            vector_filter_fields=("owner_id", "project_id"),
        )

    def get_indexed_chunk_ids(self, memory_id: str) -> list[str]:
        return [
            str(row["chunk_id"])
            for row in self.rows
            if str(row["memory_id"]) == str(memory_id) and row.get("chunk_id")
        ]


class FakeEmbeddingHTTPResponse:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def __enter__(self) -> "FakeEmbeddingHTTPResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def close(self) -> None:
        return None


def _valid_conversation() -> dict[str, Any]:
    return {
        "id": "d9fd4c95-9cb3-4fd5-b967-3027f8863210",
        "source": "manual",
        "timestamp": "2026-01-01T00:00:00Z",
        "messages": [
            {"role": "user", "text": "hello"},
            {"role": "assistant", "text": "world"},
        ],
        "metadata": {
            "imported_at": "2026-01-01T00:00:00Z",
        },
    }


def _configure_stubs(
    *,
    allow_trusted_appends: bool = False,
    chunking_strategy: str = "message",
    chunking_max_tokens: int = 800,
    chunking_overlap_tokens: int = 80,
    retrieval_vector_score_threshold: float = 7.5,
    retrieval_keyword_enabled: bool = True,
    retrieval_keyword_weight: float = 0.25,
    retrieval_metadata_weight: float = 0.15,
    graph_enabled: bool = False,
    retrieval_graph_enabled: bool = False,
    retrieval_graph_quality_gate_passed: bool = False,
    retrieval_advanced_scoring_enabled: bool = False,
) -> tuple[StubMetadataStore, StubVectorStore]:
    metadata = StubMetadataStore()
    vectors = StubVectorStore()
    mvp_ingestion.configure_runtime(
        runtime=mvp_ingestion.RuntimeDependencies(
            embedding_provider=StubEmbedder(),  # type: ignore
            metadata_store=metadata,
            vector_store=vectors,
            health_state={"mode": "ok", "vector_fallback_active": False},
            allow_trusted_appends=allow_trusted_appends,
            chunking_strategy=chunking_strategy,
            chunking_max_tokens=chunking_max_tokens,
            chunking_overlap_tokens=chunking_overlap_tokens,
            retrieval_vector_score_threshold=retrieval_vector_score_threshold,
            retrieval_keyword_enabled=retrieval_keyword_enabled,
            retrieval_keyword_weight=retrieval_keyword_weight,
            retrieval_metadata_weight=retrieval_metadata_weight,
            graph_enabled=graph_enabled,
            retrieval_graph_enabled=retrieval_graph_enabled,
            retrieval_graph_quality_gate_passed=retrieval_graph_quality_gate_passed,
            retrieval_advanced_scoring_enabled=retrieval_advanced_scoring_enabled,
        )
    )
    return metadata, vectors


def test_search_and_ask_share_one_query_planning_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_stubs(retrieval_keyword_enabled=False)
    planner_calls: list[str] = []

    def planner(query: str, _base: object) -> dict[str, str]:
        planner_calls.append(query)
        return {"semantic_query": "rewritten retrieval query"}

    mvp_ingestion._runtime().query_planner = planner
    monkeypatch.setattr(mvp_ingestion, "_answer_from_facts", lambda *_args, **_kwargs: None)

    search_result = mvp_ingestion.search("ambiguous search", include_query_plan=True)
    ask_result = mvp_ingestion.ask("ambiguous question", include_query_plan=True)

    assert planner_calls == ["ambiguous search", "ambiguous question"]
    assert search_result["diagnostics"]["query_plan"]["semantic_query"] == (
        "rewritten retrieval query"
    )
    assert ask_result["diagnostics"]["query_plan"]["semantic_query"] == (
        "rewritten retrieval query"
    )


def test_generated_summary_model_rejects_unknown_keys() -> None:
    with pytest.raises(ValueError):
        GeneratedSummary(
            id="summary:test",
            type="profile",
            target_id="user",
            text="profile_name: Tyran",
            basis="active_facts",
            provenance_status="fact_ids",
            generated_at="2026-01-01T00:00:00Z",
            unsupported_key=True,
        )


def test_generated_summary_model_dumps_enums_as_json_strings() -> None:
    summary = GeneratedSummary(
        id="summary:test",
        type=SummaryType.PROFILE,
        target_id="user",
        text="profile_name: Tyran",
        basis=SummaryBasis.ACTIVE_FACTS,
        provenance_status=SummaryProvenanceStatus.FACT_IDS,
        generated_at="2026-01-01T00:00:00Z",
    )

    payload = summary.model_dump(mode="json")

    assert payload["type"] == "profile"
    assert payload["basis"] == "active_facts"
    assert payload["provenance_status"] == "fact_ids"


def test_generated_summary_json_schema_exports_enum_values() -> None:
    schema = GeneratedSummary.model_json_schema()
    definitions = schema.get("$defs", {})

    assert definitions["SummaryType"]["enum"] == [
        "profile",
        "conversation",
        "topic",
        "project",
    ]
    assert definitions["SummaryProvenanceStatus"]["enum"] == [
        "fact_ids",
        "conversation_ids",
        "mixed",
        "none",
    ]
    assert definitions["SummaryBasis"]["enum"] == [
        "active_facts",
        "conversation_messages",
        "topic_conversations",
        "project_conversations",
    ]


def test_thread_metadata_model_rejects_unknown_keys() -> None:
    with pytest.raises(ValueError):
        ThreadMetadata(thread_id="thread-a", unsupported_key=True)


def test_thread_metadata_model_normalizes_and_exports_typed_keys() -> None:
    metadata = ThreadMetadata(
        thread_id=" thread-a ",
        upstream_thread_id=" upstream-a ",
        parent_conversation_id="11111111-1111-4111-8111-111111111111",
        related_conversation_ids=[
            "22222222-2222-4222-8222-222222222222",
            "22222222-2222-4222-8222-222222222222",
        ],
    )

    payload = metadata.to_metadata_update()

    assert payload[ThreadMetadataKey.THREAD_ID] == "thread-a"
    assert payload[ThreadMetadataKey.UPSTREAM_THREAD_ID] == "upstream-a"
    assert payload[ThreadMetadataKey.RELATED_CONVERSATION_IDS] == [
        "22222222-2222-4222-8222-222222222222"
    ]
    assert SearchResultMode.THREADS.value == "threads"


def test_handoff_provenance_model_normalizes_and_exports_typed_keys() -> None:
    provenance = HandoffProvenanceMetadata(
        source_client=" codex-cli ",
        source_session_id=" session/opaque:123 ",
    )

    payload = provenance.to_metadata_update()

    assert payload[HandoffProvenanceKey.SOURCE_CLIENT] == "codex-cli"
    assert payload[HandoffProvenanceKey.SOURCE_SESSION_ID] == "session/opaque:123"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_client", "not a slug"),
        ("source_client", "x" * 129),
        ("source_session_id", "session\nsecret"),
        ("source_session_id", "x" * 513),
    ],
)
def test_handoff_provenance_model_rejects_malformed_values(field: str, value: str) -> None:
    with pytest.raises(ValueError):
        HandoffProvenanceMetadata(**{field: value})


def test_ingest_messages_success() -> None:
    metadata, vectors = _configure_stubs()

    result = mvp_ingestion.ingest_messages(_valid_conversation(), owner_id="owner-a")

    assert result == {
        "status": "ok",
        "id": "d9fd4c95-9cb3-4fd5-b967-3027f8863210",
        "deduplicated": False,
        "appended_messages": 0,
        "embedded_chunks": 2,
        "chunks": 2,
    }
    assert "d9fd4c95-9cb3-4fd5-b967-3027f8863210" in metadata.by_id
    assert len(vectors.rows) == 2
    assert {row["owner_id"] for row in vectors.rows} == {"owner-a"}
    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    assert stored["messages"][0]["hash"].startswith("sha256:")
    assert stored["metadata"]["conversation_hash"].startswith("sha256:")
    assert stored["metadata"]["updated_at"].startswith(f"{datetime.now(UTC).year}-")


def test_ingest_messages_quarantines_secret_and_excludes_default_reads() -> None:
    metadata, vectors = _configure_stubs()
    conversation = _valid_conversation()
    secret = "sk-proj-quarantineSecretValue123456789"
    phrase = "cobalt quarantine camera"
    conversation["messages"] = [
        {"role": "user", "text": f"I own a {phrase}. API_KEY={secret}"}
    ]

    result = mvp_ingestion.ingest_messages(conversation, owner_id="owner-a")

    assert result["status"] == "quarantined"
    assert result["memory_status"] == "quarantined"
    assert result["chunks"] == 0
    assert vectors.rows == []
    stored = metadata.by_id[result["id"]]
    stored_metadata = stored["metadata"]
    assert stored_metadata["memory_status"] == "quarantined"
    assert "secret.openai_api_key" in stored_metadata["quarantine_reason_codes"]
    assert secret not in json.dumps(stored_metadata)
    assert all("match_hash" in finding for finding in stored_metadata["quarantine_findings"])
    assert mvp_ingestion.retrieve(result["id"], owner_id="owner-a") is None
    assert mvp_ingestion.search(query=phrase, owner_id="owner-a")["results"] == []
    assert mvp_ingestion.ask(question=phrase, owner_id="owner-a")["answer_basis"] == "not_found"
    quarantined = mvp_ingestion.retrieve(
        result["id"], owner_id="owner-a", memory_status="quarantined"
    )
    assert quarantined is not None
    assert quarantined["metadata"]["memory_status"] == "quarantined"
    events = getattr(metadata, "_audit_events")
    quarantine_event = next(
        event for event in events if event["event_type"] == "memory.quarantined"
    )
    assert quarantine_event["outcome"] == "quarantined"
    assert quarantine_event["reason_code"] == "sensitive_content"
    assert secret not in json.dumps(quarantine_event["metadata"])


def test_ingest_messages_allows_secret_topic_without_secret_value() -> None:
    metadata, vectors = _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {
            "role": "user",
            "text": "We should rotate the API key label, but no credential value was shared.",
        }
    ]

    result = mvp_ingestion.ingest_messages(conversation)

    assert result["status"] == "ok"
    assert metadata.by_id[result["id"]]["metadata"].get("memory_status") is None
    assert len(vectors.rows) == 1


def test_ingest_messages_allows_numeric_run_id_in_text() -> None:
    metadata, vectors = _configure_stubs()
    conversation = _valid_conversation()
    run_id = "local-1788013783047"
    conversation["messages"] = [
        {
            "role": "user",
            "text": f"Bruno API integration memory {run_id} stores contract coverage.",
        }
    ]
    conversation["metadata"]["summary"] = f"Bruno smoke conversation {run_id}."
    conversation["metadata"]["run_id"] = run_id

    result = mvp_ingestion.ingest_messages(conversation)

    assert result["status"] == "ok"
    assert metadata.by_id[result["id"]]["metadata"].get("memory_status") is None
    assert len(vectors.rows) == 1


@pytest.mark.parametrize(
    ("text", "reason_code"),
    [
        (
            "Connection string: postgresql://memory:supersecretvalue@db.local/app",
            "secret.credential_url",
        ),
        ("Payment test value 4111 1111 1111 1111", "pii.payment_card"),
        ("Passport number: X1234567", "pii.passport_number"),
    ],
)
def test_ingest_messages_quarantines_sensitive_pattern_families(
    text: str, reason_code: str
) -> None:
    metadata, vectors = _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": text}]

    result = mvp_ingestion.ingest_messages(conversation)

    assert result["status"] == "quarantined"
    assert reason_code in result["quarantine_reason_codes"]
    assert vectors.rows == []
    assert metadata.by_id[result["id"]]["metadata"]["memory_status"] == "quarantined"


def test_approve_quarantined_memory_indexes_after_review() -> None:
    metadata, vectors = _configure_stubs()
    conversation = _valid_conversation()
    secret = "sk-proj-approveQuarantineValue123456789"
    phrase = "approved quarantine camera"
    conversation["messages"] = [
        {"role": "user", "text": f"I own an {phrase}. API_KEY={secret}"}
    ]
    insert = mvp_ingestion.ingest_messages(conversation, owner_id="owner-a")

    approve = mvp_ingestion.approve_pending_memory(insert["id"], owner_id="owner-a")

    assert approve["status"] == "ok"
    assert approve["memory_status"] == "active"
    assert len(vectors.rows) == 1
    stored_metadata = metadata.by_id[insert["id"]]["metadata"]
    assert stored_metadata["memory_status"] == "active"
    assert stored_metadata["review_status_before_approval"] == "quarantined"
    assert stored_metadata["quarantine_decision"] == "approved"
    assert stored_metadata["sensitive_content_approved"] is True
    search = mvp_ingestion.search(query=phrase, owner_id="owner-a")
    assert [row["id"] for row in search["results"]] == [insert["id"]]
    events = getattr(metadata, "_audit_events")
    approved = next(event for event in events if event["event_type"] == "memory.approved")
    assert approved["metadata"]["review_status_before_approval"] == "quarantined"


def test_reject_quarantined_memory_keeps_it_hidden() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {
            "role": "user",
            "text": "Remember cobalt quarantine notes and SSN 123-45-6789.",
        }
    ]
    insert = mvp_ingestion.ingest_messages(conversation, owner_id="owner-a")

    reject = mvp_ingestion.reject_pending_memory(insert["id"], owner_id="owner-a")

    assert reject["status"] == "ok"
    assert reject["memory_status"] == "rejected"
    stored_metadata = metadata.by_id[insert["id"]]["metadata"]
    assert stored_metadata["memory_status"] == "rejected"
    assert stored_metadata["review_status_before_rejection"] == "quarantined"
    assert stored_metadata["quarantine_decision"] == "rejected"
    assert mvp_ingestion.retrieve(insert["id"], owner_id="owner-a") is None
    rejected = mvp_ingestion.retrieve(
        insert["id"], owner_id="owner-a", memory_status="rejected"
    )
    assert rejected is not None
    assert rejected["metadata"]["memory_status"] == "rejected"


def test_ingest_messages_stores_generated_conversation_topic_and_project_summaries() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["title"] = "GPU rollout"
    conversation["messages"] = [
        {"role": "user", "text": "Build FastAPI endpoint with MCP and SQLite search."},
        {"role": "assistant", "text": "Use pytest for tests and add docker setup."},
    ]

    mvp_ingestion.ingest_messages(conversation, owner_id="owner-a", project_id="project-a")

    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    generated = stored["metadata"]["generated_summary"]
    summaries = metadata._generated_summaries
    conversation_summary = summaries[generated["id"]]
    topic_summaries = [
        summaries[summary_id]
        for summary_id in stored["metadata"]["generated_topic_summary_ids"]
    ]
    project_summary = summaries[stored["metadata"]["generated_project_summary_id"]]

    assert conversation_summary["type"] == "conversation"
    assert conversation_summary["basis"] == "conversation_messages"
    assert conversation_summary["target_id"] == stored["id"]
    assert conversation_summary["owner_id"] == "owner-a"
    assert conversation_summary["project_id"] == "project-a"
    assert conversation_summary["provenance_status"] == "conversation_ids"
    assert conversation_summary["provenance"][0]["conversation_id"] == stored["id"]
    assert conversation_summary["provenance"][0]["source_message_indexes"] == [0, 1]
    assert "GPU rollout" in conversation_summary["text"]
    assert generated["text"] == conversation_summary["text"]
    assert {summary["type"] for summary in topic_summaries} == {"topic"}
    assert {summary["basis"] for summary in topic_summaries} == {"topic_conversations"}
    assert "mcp" in {summary["target_id"] for summary in topic_summaries}
    assert project_summary["type"] == "project"
    assert project_summary["basis"] == "project_conversations"
    assert project_summary["target_id"] == "project-a"


def test_ingest_messages_generates_auto_tags_without_overwriting_manual_tags() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["source"] = "codex"
    conversation["title"] = "Velvet Lantern"
    conversation["metadata"]["tags"] = ["manual", "mcp"]
    conversation["messages"] = [
        {"role": "user", "text": "Velvet Lantern uses MCP and FastAPI."},
        {"role": "assistant", "text": "The creator is Ada Lovelace."},
    ]

    mvp_ingestion.ingest_messages(conversation)

    stored_metadata = metadata.by_id[conversation["id"]]["metadata"]
    assert stored_metadata["tags"] == ["manual", "mcp"]
    assert "mcp" not in stored_metadata["auto_tags"]
    assert "source:codex" in stored_metadata["auto_tags"]
    assert "velvet-lantern" in stored_metadata["auto_tags"]
    assert "fact:creator" in stored_metadata["auto_tags"]
    assert stored_metadata["tag_sources"]["fact:creator"] == ["fact_predicate"]


def test_ingest_messages_promotes_upstream_thread_metadata() -> None:
    metadata, _ = _configure_stubs()
    parent = _valid_conversation()
    parent["id"] = "11111111-1111-4111-8111-111111111111"
    mvp_ingestion.ingest_messages(parent)
    conversation = _valid_conversation()
    conversation["id"] = "33333333-3333-4333-8333-333333333333"
    conversation["messages"] = [{"role": "user", "text": "Continue parent work"}]
    conversation["source"] = "codex"
    conversation["metadata"]["upstream_thread_id"] = "session-42"
    conversation["metadata"]["parent_conversation_id"] = "11111111-1111-4111-8111-111111111111"
    conversation["metadata"]["related_conversation_ids"] = [
        "22222222-2222-4222-8222-222222222222",
        "22222222-2222-4222-8222-222222222222",
    ]

    mvp_ingestion.ingest_messages(conversation)

    stored_metadata = metadata.by_id[conversation["id"]]["metadata"]
    assert stored_metadata["thread_id"] == "codex:session-42"
    assert stored_metadata["upstream_thread_id"] == "session-42"
    assert stored_metadata["parent_conversation_id"] == "11111111-1111-4111-8111-111111111111"
    assert stored_metadata["related_conversation_ids"] == [
        "22222222-2222-4222-8222-222222222222"
    ]


def test_ingest_messages_validates_immutable_parent_lineage() -> None:
    metadata, _ = _configure_stubs()
    parent = _valid_conversation()
    parent["id"] = "11111111-1111-4111-8111-111111111111"
    parent["metadata"]["handoff_at"] = "2026-01-01T00:00:00Z"
    mvp_ingestion.ingest_messages(parent)

    continuation = _valid_conversation()
    continuation["id"] = "22222222-2222-4222-8222-222222222222"
    continuation["messages"] = [{"role": "user", "text": "Continue the handoff"}]
    continuation["metadata"].update(
        {
            "handoff_at": "2026-01-02T00:00:00Z",
            "parent_conversation_id": parent["id"],
        }
    )
    mvp_ingestion.ingest_messages(continuation)

    stored_parent = metadata.by_id[parent["id"]]
    assert "parent_conversation_id" not in stored_parent["metadata"]
    retrieved = mvp_ingestion.retrieve(continuation["id"])
    assert retrieved is not None
    assert retrieved["lineage"] == {
        "ancestors": [{"id": parent["id"]}],
        "max_depth": 16,
        "truncated": False,
        "missing_history": False,
        "cycle_detected": False,
    }


@pytest.mark.parametrize(
    ("parent_id", "error_code"),
    [
        ("33333333-3333-4333-8333-333333333333", "lineage_parent_not_found"),
        ("22222222-2222-4222-8222-222222222222", "lineage_self_link"),
    ],
)
def test_ingest_messages_rejects_invalid_lineage_parent(
    parent_id: str, error_code: str
) -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["id"] = "22222222-2222-4222-8222-222222222222"
    conversation["metadata"]["parent_conversation_id"] = parent_id

    with pytest.raises(ValueError, match=error_code):
        mvp_ingestion.ingest_messages(conversation)


def test_ingest_messages_rejects_cyclic_existing_lineage() -> None:
    metadata, _ = _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["metadata"]["parent_conversation_id"] = (
        "22222222-2222-4222-8222-222222222222"
    )
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["metadata"]["parent_conversation_id"] = first["id"]
    metadata.insert(first)
    metadata.insert(second)
    child = _valid_conversation()
    child["id"] = "33333333-3333-4333-8333-333333333333"
    child["metadata"]["parent_conversation_id"] = first["id"]

    with pytest.raises(ValueError, match="lineage_cycle"):
        mvp_ingestion.ingest_messages(child)


def test_search_uses_generated_summary_metadata_without_returning_it_as_chunk_text() -> None:
    metadata, vectors = _configure_stubs(retrieval_vector_score_threshold=0.5)
    conversation = _valid_conversation()
    conversation["title"] = "Obsidian Quartz"
    conversation["messages"] = [{"role": "user", "text": "We discussed deployment notes."}]
    mvp_ingestion.ingest_messages(conversation)
    vectors.rows = []

    search_result = mvp_ingestion.search(query="Obsidian Quartz", top_k=5)

    assert search_result["results"][0]["id"] == conversation["id"]
    assert search_result["results"][0]["text"] == "We discussed deployment notes."
    generated = search_result["results"][0]["conversation"]["metadata"]["generated_summary"]
    assert generated["type"] == "conversation"
    assert "Obsidian Quartz" in generated["text"]


def test_ingest_messages_preserves_bounded_metadata_summary() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["metadata"]["summary"] = "  Discussed search recall\nand profile context.  "

    mvp_ingestion.ingest_messages(conversation)

    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    assert stored["metadata"]["summary"] == "Discussed search recall and profile context."


def test_ingest_messages_rejects_non_string_metadata_summary() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["metadata"]["summary"] = ["not", "a", "summary"]

    with pytest.raises(ValueError, match="metadata.summary must be a string"):
        mvp_ingestion.ingest_messages(conversation)


def test_ingest_messages_rejects_long_metadata_summary() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["metadata"]["summary"] = "x" * 2001

    with pytest.raises(ValueError, match="metadata.summary exceeds max length"):
        mvp_ingestion.ingest_messages(conversation)


def test_ingest_messages_deduplicates_exact_content_before_embedding() -> None:
    metrics.reset()
    metadata, vectors = _configure_stubs()
    embedder = mvp_ingestion._runtime().embedding_provider
    assert isinstance(embedder, StubEmbedder)

    first = mvp_ingestion.ingest_messages(_valid_conversation())
    embedding_calls_after_first = len(embedder.calls)
    vector_calls_after_first = len(vectors.insert_calls)
    duplicate = _valid_conversation()
    duplicate["id"] = "a2ea9782-cb05-4b93-9ce7-2edcfa3c6461"
    second = mvp_ingestion.ingest_messages(duplicate)

    assert second == {
        "status": "ok",
        "id": first["id"],
        "deduplicated": True,
        "appended_messages": 0,
        "embedded_chunks": 0,
        "chunks": 0,
    }
    assert len(metadata.by_id) == 1
    assert len(vectors.rows) == 2
    assert len(embedder.calls) == embedding_calls_after_first
    assert len(vectors.insert_calls) == vector_calls_after_first
    assert (
        metrics.snapshot()["counters"][
            "memory_ingestion_duplicate_short_circuits_total{vector_provider=unknown}"
        ]
        == 1
    )


def test_exact_duplicate_repairs_missing_vector_chunks() -> None:
    _, vectors = _configure_stubs()
    embedder = mvp_ingestion._runtime().embedding_provider
    assert isinstance(embedder, StubEmbedder)
    first = mvp_ingestion.ingest_messages(_valid_conversation())
    vectors.rows.pop()
    embedding_calls_after_first = len(embedder.calls)

    duplicate = _valid_conversation()
    duplicate["id"] = "a2ea9782-cb05-4b93-9ce7-2edcfa3c6461"
    result = mvp_ingestion.ingest_messages(duplicate)

    assert result["id"] == first["id"]
    assert result["deduplicated"] is True
    assert result["embedded_chunks"] == 2
    assert len(embedder.calls) == embedding_calls_after_first + 1
    assert len(vectors.rows) == 2


def test_exact_duplicate_repairs_stale_pending_manifest_without_reembedding() -> None:
    metadata, vectors = _configure_stubs()
    embedder = mvp_ingestion._runtime().embedding_provider
    assert isinstance(embedder, StubEmbedder)
    first = mvp_ingestion.ingest_messages(_valid_conversation())
    stored = metadata.by_id[first["id"]]
    manifest = stored["metadata"][MetadataField.INDEX_CHUNKS.value]
    for chunk in manifest:
        chunk[IndexChunkField.INDEX_STATE.value] = IndexState.PENDING.value
    embedding_calls_after_first = len(embedder.calls)
    vector_calls_after_first = len(vectors.insert_calls)

    result = mvp_ingestion.ingest_messages(_valid_conversation())

    assert result["embedded_chunks"] == 0
    assert len(embedder.calls) == embedding_calls_after_first
    assert len(vectors.insert_calls) == vector_calls_after_first
    assert {chunk[IndexChunkField.INDEX_STATE.value] for chunk in manifest} == {
        IndexState.INDEXED.value
    }


def test_ingest_messages_appends_only_new_same_id_messages() -> None:
    metadata, vectors = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    mvp_ingestion.ingest_messages(base)
    summary_upserts_after_base = len(metadata.generated_summary_upserts)
    longer = _valid_conversation()
    longer["messages"] = [
        {"role": "user", "text": "hello"},
        {"role": "assistant", "text": "world"},
        {"role": "user", "text": "next"},
    ]

    result = mvp_ingestion.ingest_messages(longer)

    assert result["deduplicated"] is False
    assert result["appended_messages"] == 1
    assert result["embedded_chunks"] == 1
    assert len(metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]["messages"]) == 3
    assert [row["chunk_index"] for row in vectors.rows] == [0, 1, 2]
    generated = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]["metadata"][
        "generated_summary"
    ]
    summary = metadata._generated_summaries[generated["id"]]
    assert summary["provenance"][0]["source_message_indexes"] == [0, 1, 2]
    assert "next" in summary["text"]
    stored_metadata = metadata.by_id[base["id"]]["metadata"]
    expected_summary_writes = 2 + len(stored_metadata["generated_topic_summary_ids"])
    assert len(metadata.generated_summary_upserts) - summary_upserts_after_base == (
        expected_summary_writes
    )


def test_trusted_full_history_append_reuses_verified_conversation_hash(monkeypatch) -> None:
    original_hash_ordered_messages = mvp_ingestion.hash_ordered_messages
    hashed_message_counts: list[int] = []

    def recording_hash(messages: list[dict[str, Any]]) -> str:
        hashed_message_counts.append(len(messages))
        return original_hash_ordered_messages(messages)

    monkeypatch.setattr(mvp_ingestion, "hash_ordered_messages", recording_hash)
    metadata, _ = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    mvp_ingestion.ingest_messages(base)
    hashed_message_counts.clear()
    longer = _valid_conversation()
    longer["messages"] = [
        *base["messages"],
        {"role": "user", "text": "next"},
    ]

    mvp_ingestion.ingest_messages(longer)

    stored = metadata.by_id[str(base["id"])]
    assert hashed_message_counts == [3]
    raw_hash = original_hash_ordered_messages(stored["messages"])
    expected_hash = mvp_ingestion._project_scoped_conversation_hash(
        raw_hash, project_id=mvp_ingestion.LOCAL_DEFAULT_PROJECT_ID
    )
    assert stored["metadata"]["conversation_hash"] == expected_hash

    repeated = mvp_ingestion.ingest_messages(longer)

    assert repeated["deduplicated"] is True
    assert repeated["embedded_chunks"] == 0
    assert hashed_message_counts == [3, 3]


def test_trusted_sibling_append_reports_divergence_without_mutation(monkeypatch) -> None:
    original_hash_ordered_messages = mvp_ingestion.hash_ordered_messages
    hashed_message_counts: list[int] = []

    def recording_hash(messages: list[dict[str, Any]]) -> str:
        hashed_message_counts.append(len(messages))
        return original_hash_ordered_messages(messages)

    monkeypatch.setattr(mvp_ingestion, "hash_ordered_messages", recording_hash)
    metadata, _ = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    base["source"] = "opencode"
    base["metadata"]["upstream_thread_id"] = "thread-hash-fallback"
    base["messages"] = [{"role": "user", "text": "first thread note"}]
    mvp_ingestion.ingest_messages(base)
    first = _valid_conversation()
    first["id"] = "22222222-2222-4222-8222-222222222222"
    first["source"] = "opencode"
    first["metadata"]["upstream_thread_id"] = "thread-hash-fallback"
    first["messages"] = [
        *base["messages"],
        {"role": "assistant", "text": "first continuation"},
    ]
    mvp_ingestion.ingest_messages(first)
    stored_hash = metadata.by_id[str(base["id"])]["metadata"]["conversation_hash"]
    hashed_message_counts.clear()
    sibling = _valid_conversation()
    sibling["id"] = "33333333-3333-4333-8333-333333333333"
    sibling["source"] = "opencode"
    sibling["metadata"]["upstream_thread_id"] = "thread-hash-fallback"
    sibling["messages"] = [
        *base["messages"],
        {"role": "assistant", "text": "sibling continuation"},
    ]

    with pytest.raises(ValueError, match="divergent message history"):
        mvp_ingestion.ingest_messages(sibling)

    stored = metadata.by_id[str(base["id"])]
    assert hashed_message_counts == [2]
    assert stored["metadata"]["conversation_hash"] == stored_hash
    assert [message["text"] for message in stored["messages"]] == [
        "first thread note",
        "first continuation",
    ]


def test_trusted_append_extracts_facts_only_from_new_messages() -> None:
    metadata, _ = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    base["messages"] = [
        {"role": "user", "text": "hello"},
    ]
    mvp_ingestion.ingest_messages(base)

    appended = _valid_conversation()
    appended["messages"] = [
        {"role": "user", "text": "hello"},
        {"role": "user", "text": "I own a compact camera with zoom lens, cherry."},
    ]
    mvp_ingestion.ingest_messages(appended)

    facts = metadata._facts
    assert len(facts) == 1
    assert facts[0]["predicate"] == "owns_item"
    assert facts[0]["source_message_indexes"] == [1]


def test_trusted_append_continues_same_upstream_thread_with_new_id() -> None:
    metadata, vectors = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    base["source"] = "opencode"
    base["metadata"]["upstream_thread_id"] = "thread-alpha"
    base["messages"] = [{"role": "user", "text": "first thread note"}]
    mvp_ingestion.ingest_messages(base)

    continuation = _valid_conversation()
    continuation["id"] = "22222222-2222-4222-8222-222222222222"
    continuation["source"] = "opencode"
    continuation["metadata"]["upstream_thread_id"] = "thread-alpha"
    continuation["messages"] = [
        {"role": "user", "text": "first thread note"},
        {"role": "assistant", "text": "second thread note"},
    ]

    result = mvp_ingestion.ingest_messages(continuation)

    assert result["id"] == base["id"]
    assert result["appended_messages"] == 1
    stored = metadata.by_id[base["id"]]
    assert stored["metadata"]["thread_id"] == "opencode:thread-alpha"
    assert [message["text"] for message in stored["messages"]] == [
        "first thread note",
        "second thread note",
    ]
    assert [row["chunk_index"] for row in vectors.rows] == [0, 1]


def test_trusted_append_resolves_registered_import_by_stable_session_identity() -> None:
    metadata, _ = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    base["source"] = "opencode"
    base["metadata"].update(
        {
            "import_parser": "opencode-session-json",
            "source_session_id": "session-alpha",
        }
    )
    base["messages"] = [{"role": "user", "text": "first imported note"}]
    mvp_ingestion.ingest_messages(base)

    continuation = _valid_conversation()
    continuation["id"] = "22222222-2222-4222-8222-222222222222"
    continuation["source"] = "opencode"
    continuation["metadata"].update(
        {
            "import_parser": "opencode-session-json",
            "source_session_id": "session-alpha",
        }
    )
    continuation["messages"] = [
        {"role": "user", "text": "first imported note"},
        {"role": "assistant", "text": "second imported note"},
    ]

    result = mvp_ingestion.ingest_messages(continuation)

    assert result["id"] == base["id"]
    assert result["appended_messages"] == 1
    stored = metadata.by_id[base["id"]]
    assert stored["metadata"]["imported_session_identity"].startswith("sha256:")


def test_trusted_append_rejects_sibling_same_thread_continuation() -> None:
    metadata, vectors = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    base["source"] = "opencode"
    base["metadata"]["upstream_thread_id"] = "thread-sibling"
    base["messages"] = [{"role": "user", "text": "first thread note"}]
    mvp_ingestion.ingest_messages(base)

    first_continuation = _valid_conversation()
    first_continuation["id"] = "22222222-2222-4222-8222-222222222222"
    first_continuation["source"] = "opencode"
    first_continuation["metadata"]["upstream_thread_id"] = "thread-sibling"
    first_continuation["messages"] = [
        {"role": "user", "text": "first thread note"},
        {"role": "assistant", "text": "codex continuation"},
    ]
    second_continuation = _valid_conversation()
    second_continuation["id"] = "33333333-3333-4333-8333-333333333333"
    second_continuation["source"] = "opencode"
    second_continuation["metadata"]["upstream_thread_id"] = "thread-sibling"
    second_continuation["messages"] = [
        {"role": "user", "text": "first thread note"},
        {"role": "assistant", "text": "copilot continuation"},
    ]

    first_result = mvp_ingestion.ingest_messages(first_continuation)
    with pytest.raises(ValueError, match="divergent message history"):
        mvp_ingestion.ingest_messages(second_continuation)

    assert first_result["id"] == base["id"]
    assert first_result["appended_messages"] == 1
    stored = metadata.by_id[base["id"]]
    assert [message["text"] for message in stored["messages"]] == [
        "first thread note",
        "codex continuation",
    ]
    assert [row["chunk_index"] for row in vectors.rows] == [0, 1]


def test_imported_session_identity_reconciles_without_general_append_trust() -> None:
    metadata, _ = _configure_stubs(allow_trusted_appends=False)
    base = _valid_conversation()
    base["source"] = "opencode"
    base["metadata"].update(
        {
            "import_parser": "opencode-session-json",
            "source_session_id": "session-without-general-append-trust",
        }
    )
    base["messages"] = [{"role": "user", "text": "first imported note"}]
    mvp_ingestion.ingest_messages(base)

    continuation = _valid_conversation()
    continuation["id"] = "22222222-2222-4222-8222-222222222222"
    continuation["source"] = "opencode"
    continuation["metadata"].update(
        {
            "import_parser": "opencode-session-json",
            "source_session_id": "session-without-general-append-trust",
        }
    )
    continuation["messages"] = [
        {"role": "user", "text": "first imported note"},
        {"role": "assistant", "text": "second imported note"},
    ]

    result = mvp_ingestion.ingest_messages(continuation)

    assert result["id"] == base["id"]
    assert result["appended_messages"] == 1


def test_trusted_append_ignores_strict_prefix_as_stale() -> None:
    metadata, vectors = _configure_stubs(allow_trusted_appends=True)
    current = _valid_conversation()
    current["source"] = "opencode"
    current["metadata"]["upstream_thread_id"] = "thread-stale"
    current["messages"] = [
        {"role": "user", "text": "first thread note"},
        {"role": "assistant", "text": "current thread note"},
    ]
    mvp_ingestion.ingest_messages(current)
    vector_calls = list(vectors.insert_calls)
    summary_upserts = list(metadata.generated_summary_upserts)

    stale = _valid_conversation()
    stale["id"] = "22222222-2222-4222-8222-222222222222"
    stale["source"] = "opencode"
    stale["metadata"]["upstream_thread_id"] = "thread-stale"
    stale["messages"] = [{"role": "user", "text": "first thread note"}]

    result = mvp_ingestion.ingest_messages(stale)

    assert result["stale"] is True
    assert result["appended_messages"] == 0
    assert result["embedded_chunks"] == 0
    assert vectors.insert_calls == vector_calls
    assert metadata.generated_summary_upserts == summary_upserts
    stored = metadata.by_id[current["id"]]
    assert [message["text"] for message in stored["messages"]] == [
        "first thread note",
        "current thread note",
    ]


def test_trusted_append_returns_retryable_conflict_after_bounded_storage_races() -> None:
    metadata, vectors = _configure_stubs(allow_trusted_appends=True)
    base = _valid_conversation()
    mvp_ingestion.ingest_messages(base)
    vector_calls = list(vectors.insert_calls)
    metadata.append_conflicts_remaining = 3
    longer = _valid_conversation()
    longer["messages"].append({"role": "user", "text": "next"})

    with pytest.raises(ValueError, match="concurrent_append_conflict: retry import"):
        mvp_ingestion.ingest_messages(longer)

    assert vectors.insert_calls == vector_calls
    assert len(metadata.by_id[base["id"]]["messages"]) == 2


def test_trusted_append_rejects_middle_message_edit() -> None:
    metadata, vectors = _configure_stubs(allow_trusted_appends=True)
    current = _valid_conversation()
    current["source"] = "opencode"
    current["metadata"]["upstream_thread_id"] = "thread-middle-edit"
    current["messages"] = [
        {"role": "user", "text": "first"},
        {"role": "assistant", "text": "second"},
        {"role": "user", "text": "third"},
    ]
    mvp_ingestion.ingest_messages(current)
    vector_calls = list(vectors.insert_calls)

    edited = _valid_conversation()
    edited["id"] = "22222222-2222-4222-8222-222222222222"
    edited["source"] = "opencode"
    edited["metadata"]["upstream_thread_id"] = "thread-middle-edit"
    edited["messages"] = [
        {"role": "user", "text": "first"},
        {"role": "assistant", "text": "edited second"},
        {"role": "user", "text": "third"},
    ]

    with pytest.raises(ValueError, match="divergent message history"):
        mvp_ingestion.ingest_messages(edited)

    assert vectors.insert_calls == vector_calls
    assert [message["text"] for message in metadata.by_id[current["id"]]["messages"]] == [
        "first",
        "second",
        "third",
    ]


def test_ingest_messages_rejects_same_id_append_without_trust() -> None:
    metadata, _ = _configure_stubs()
    mvp_ingestion.ingest_messages(_valid_conversation())
    summary_upserts_after_insert = len(metadata.generated_summary_upserts)
    longer = _valid_conversation()
    longer["messages"] = [
        {"role": "user", "text": "hello"},
        {"role": "assistant", "text": "world"},
        {"role": "user", "text": "next"},
    ]

    with pytest.raises(ValueError, match="unauthorized_update"):
        mvp_ingestion.ingest_messages(longer)

    assert len(metadata.generated_summary_upserts) == summary_upserts_after_insert


def test_ingest_messages_rejects_conflicting_same_id_history() -> None:
    _configure_stubs(allow_trusted_appends=True)
    mvp_ingestion.ingest_messages(_valid_conversation())
    conflict = _valid_conversation()
    conflict["messages"][0]["text"] = "edited"

    with pytest.raises(ValueError, match="duplicate_conflict"):
        mvp_ingestion.ingest_messages(conflict)


def test_normalize_rejects_bad_client_hash() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"][0]["hash"] = "sha256:" + ("0" * 64)

    with pytest.raises(ValueError, match="hash does not match"):
        mvp_ingestion.ingest_messages(conversation)


def test_ingest_messages_rejects_invalid_timestamp_before_storage() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["timestamp"] = "not-a-date"

    with pytest.raises(ValueError, match="timestamp must be an ISO-8601 datetime"):
        mvp_ingestion.ingest_messages(conversation)


def test_http_embedding_provider_uses_openai_compatible_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[Any] = []

    def fake_urlopen(request: Any, timeout: int) -> FakeEmbeddingHTTPResponse:
        requests.append((request, timeout))
        assert json.loads(request.data.decode("utf-8")) == {
            "model": "nomic-embed-text",
            "input": ["alpha", "beta"],
        }
        return FakeEmbeddingHTTPResponse(
            {
                "data": [
                    {"embedding": [1, 2, 3]},
                    {"embedding": [4.5, 5.5, 6.5]},
                ]
            }
        )

    monkeypatch.setattr(mvp_ingestion.urllib.request, "urlopen", fake_urlopen)

    provider = mvp_ingestion.HttpEmbeddingProvider(
        embedding_model="nomic-embed-text",
        dimension=3,
        base_url="http://127.0.0.1:11434/v1/",
        api_key="test-key",
    )

    assert provider.embed_texts(["alpha", "beta"]) == [
        [1.0, 2.0, 3.0],
        [4.5, 5.5, 6.5],
    ]
    request, timeout = requests[0]
    assert request.full_url == "http://127.0.0.1:11434/v1/embeddings"
    assert request.headers["Authorization"] == "Bearer test-key"
    assert timeout == 60


def test_http_embedding_provider_restores_response_index_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(_request: Any, timeout: int) -> FakeEmbeddingHTTPResponse:
        assert timeout == 60
        return FakeEmbeddingHTTPResponse(
            {
                "data": [
                    {"index": 1, "embedding": [4, 5, 6]},
                    {"index": 0, "embedding": [1, 2, 3]},
                ]
            }
        )

    monkeypatch.setattr(mvp_ingestion.urllib.request, "urlopen", fake_urlopen)
    provider = mvp_ingestion.HttpEmbeddingProvider(dimension=3, api_key="test-key")

    assert provider.embed_texts(["alpha", "beta"]) == [
        [1.0, 2.0, 3.0],
        [4.0, 5.0, 6.0],
    ]


@pytest.mark.parametrize(
    "data",
    [
        [
            {"index": 0, "embedding": [1, 2, 3]},
            {"index": 0, "embedding": [4, 5, 6]},
        ],
        [
            {"index": 0, "embedding": [1, 2, 3]},
            {"embedding": [4, 5, 6]},
        ],
    ],
)
def test_http_embedding_provider_rejects_ambiguous_response_indexes(
    monkeypatch: pytest.MonkeyPatch,
    data: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr(
        mvp_ingestion.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: FakeEmbeddingHTTPResponse({"data": data}),
    )
    provider = mvp_ingestion.HttpEmbeddingProvider(dimension=3, api_key="test-key")

    with pytest.raises(RuntimeError, match="invalid index|mixes indexed"):
        provider.embed_texts(["alpha", "beta"])


def test_embed_chunks_uses_provider_batch_limits_and_preserves_mapping() -> None:
    class BoundedEmbedder:
        dimension = 2
        max_batch_size = 2
        max_batch_input_bytes = 12

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            self.calls.append(list(texts))
            return [[float(ord(text[0])), float(len(text))] for text in texts]

    embedder = BoundedEmbedder()
    mvp_ingestion.configure_runtime(
        runtime=mvp_ingestion.RuntimeDependencies(
            embedding_provider=embedder,
            metadata_store=StubMetadataStore(),
            vector_store=StubVectorStore(),
            health_state={"embedding": {"provider": "test", "model": "bounded"}},
        )
    )
    chunks = [
        {
            "chunk_id": f"chunk-{index}",
            "chunk_index": index,
            "message_hash": f"hash-{index}",
            "role": "user",
            "text": text,
        }
        for index, text in enumerate(["aa", "bbb", "cc", "d"])
    ]

    embeddings = mvp_ingestion.embed_chunks(chunks)

    assert embedder.calls == [["aa", "bbb"], ["cc", "d"]]
    assert [row["chunk_id"] for row in embeddings] == [
        "chunk-0",
        "chunk-1",
        "chunk-2",
        "chunk-3",
    ]
    assert [row["vector"] for row in embeddings] == [
        [97.0, 2.0],
        [98.0, 3.0],
        [99.0, 2.0],
        [100.0, 1.0],
    ]


def test_embed_chunks_recovers_from_provider_input_length_errors() -> None:
    class LengthLimitedEmbedder:
        dimension = 2
        max_batch_size = 8

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            self.calls.append(list(texts))
            if any(len(text) > 12 for text in texts):
                raise RuntimeError("Embedding endpoint returned HTTP 400: input too long")
            return [[float(len(text)), float(index)] for index, text in enumerate(texts)]

    embedder = LengthLimitedEmbedder()
    metadata = StubMetadataStore()
    conversation = {
        "id": "11111111-2222-4333-8444-555555555555",
        "metadata": {
            "index_chunks": [
                {
                    "chunk_id": "chunk-0",
                    "chunk_index": 0,
                    "message_hash": "hash-0",
                    "role": "user",
                    "text": "alpha beta gamma delta",
                    "index_state": "pending_index",
                }
            ]
        },
    }
    chunks = [
        {
            "chunk_id": "chunk-0",
            "chunk_index": 0,
            "message_hash": "hash-0",
            "role": "user",
            "text": "alpha beta gamma delta",
        }
    ]
    mvp_ingestion.configure_runtime(
        runtime=mvp_ingestion.RuntimeDependencies(
            embedding_provider=embedder,
            metadata_store=metadata,
            vector_store=StubVectorStore(),
            health_state={"embedding": {"provider": "test", "model": "limited"}},
            chunking_overlap_tokens=0,
        )
    )

    embeddings = mvp_ingestion.embed_chunks(chunks, conversation=conversation)

    assert embedder.calls == [
        ["alpha beta gamma delta"],
        ["alpha beta"],
        ["gamma delta"],
    ]
    assert [chunk["text"] for chunk in chunks] == ["alpha beta", "gamma delta"]
    assert [row["text"] for row in embeddings] == ["alpha beta", "gamma delta"]
    assert [chunk["text"] for chunk in conversation["metadata"]["index_chunks"]] == [
        "alpha beta",
        "gamma delta",
    ]
    assert metadata.by_id[conversation["id"]] is conversation


def test_embed_chunks_rejects_one_input_above_provider_byte_limit() -> None:
    embedder = StubEmbedder()
    embedder.max_batch_size = 2
    embedder.max_batch_input_bytes = 7
    mvp_ingestion.configure_runtime(
        runtime=mvp_ingestion.RuntimeDependencies(
            embedding_provider=embedder,  # type: ignore[arg-type]
            metadata_store=StubMetadataStore(),
            vector_store=StubVectorStore(),
            health_state={},
        )
    )
    chunks = [
        {
            "chunk_id": "chunk-0",
            "chunk_index": 0,
            "message_hash": "hash-0",
            "role": "user",
            "text": "éé",
        }
    ]

    with pytest.raises(ValueError, match="max_batch_input_bytes"):
        mvp_ingestion.embed_chunks(chunks)
    assert embedder.calls == []


def test_ingestion_does_not_write_vectors_when_a_later_embedding_batch_fails() -> None:
    class FailingSecondBatchEmbedder:
        dimension = 2
        max_batch_size = 2
        max_batch_input_bytes = 100

        def __init__(self) -> None:
            self.calls = 0

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("synthetic second-batch failure")
            return [[float(len(text)), 0.0] for text in texts]

    metadata = StubMetadataStore()
    vectors = StubVectorStore()
    embedder = FailingSecondBatchEmbedder()
    mvp_ingestion.configure_runtime(
        runtime=mvp_ingestion.RuntimeDependencies(
            embedding_provider=embedder,
            metadata_store=metadata,
            vector_store=vectors,
            health_state={"mode": "ok"},
        )
    )
    conversation = _valid_conversation()
    conversation["messages"].append({"role": "user", "text": "third batch item"})

    with pytest.raises(RuntimeError, match="synthetic second-batch failure"):
        mvp_ingestion.ingest_messages(conversation)

    assert embedder.calls == 2
    assert vectors.insert_calls == []
    assert vectors.rows == []


def test_http_embedding_provider_redacts_http_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(_request: Any, timeout: int) -> Any:
        _ = timeout
        raise mvp_ingestion.urllib.error.HTTPError(
            url="http://127.0.0.1:11434/v1/embeddings",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=FakeEmbeddingHTTPResponse({"error": "api_key=secret-key"}),
        )

    monkeypatch.setattr(mvp_ingestion.urllib.request, "urlopen", fake_urlopen)
    provider = mvp_ingestion.HttpEmbeddingProvider(dimension=3, api_key="secret-key")

    with pytest.raises(RuntimeError) as exc_info:
        provider.embed_texts(["alpha"])

    message = str(exc_info.value)
    assert "HTTP 401" in message
    assert "secret-key" not in message
    assert "***" in message


@pytest.mark.parametrize("component", [float("nan"), float("inf"), float("-inf"), True])
def test_http_embedding_provider_rejects_invalid_vector_components(
    monkeypatch: pytest.MonkeyPatch,
    component: object,
) -> None:
    def fake_urlopen(_request: Any, timeout: int) -> FakeEmbeddingHTTPResponse:
        _ = timeout
        return FakeEmbeddingHTTPResponse({"data": [{"embedding": [1, component, 3]}]})

    monkeypatch.setattr(mvp_ingestion.urllib.request, "urlopen", fake_urlopen)
    provider = mvp_ingestion.HttpEmbeddingProvider(dimension=3, api_key="test-key")

    with pytest.raises(
        RuntimeError, match="Embedding endpoint returned an invalid vector component"
    ):
        provider.embed_texts(["alpha"])


def test_validate_conversation_enforces_schema_formats() -> None:
    conversation = _valid_conversation()
    normalized = mvp_ingestion.normalize_conversation_json(conversation)

    normalized["id"] = "not-a-uuid"
    with pytest.raises(jsonschema.ValidationError, match="is not a 'uuid'"):
        ingestion_validate.validate_conversation(normalized)

    normalized = mvp_ingestion.normalize_conversation_json(conversation)
    normalized["metadata"]["updated_at"] = "not-a-date"
    with pytest.raises(jsonschema.ValidationError, match="is not a 'date-time'"):
        ingestion_validate.validate_conversation(normalized)


def test_validate_json_compiles_schema_once_per_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_stubs()
    compile_calls = 0
    original_compile = mvp_ingestion.compile_conversation_validator

    def counting_compile(schema: dict[str, Any]) -> Any:
        nonlocal compile_calls
        compile_calls += 1
        return original_compile(schema)

    monkeypatch.setattr(mvp_ingestion, "compile_conversation_validator", counting_compile)
    normalized = mvp_ingestion.normalize_conversation_json(_valid_conversation())

    mvp_ingestion.validate_json(normalized)
    mvp_ingestion.validate_json(normalized)

    assert compile_calls == 1


def test_validate_conversation_enforces_handoff_provenance_bounds() -> None:
    normalized = mvp_ingestion.normalize_conversation_json(_valid_conversation())
    normalized["metadata"]["source_client"] = "not a slug"

    with pytest.raises(jsonschema.ValidationError, match="does not match"):
        ingestion_validate.validate_conversation(normalized)

    normalized = mvp_ingestion.normalize_conversation_json(_valid_conversation())
    normalized["metadata"]["source_session_id"] = "x" * 513

    with pytest.raises(jsonschema.ValidationError, match="is too long"):
        ingestion_validate.validate_conversation(normalized)


@pytest.mark.parametrize(
    "timestamp",
    ["2026-01-01", "2026-01-01 00:00:00Z", "2026-01-01T00:00:00"],
)
def test_validate_conversation_rejects_non_rfc3339_datetimes(timestamp: str) -> None:
    normalized = mvp_ingestion.normalize_conversation_json(_valid_conversation())
    normalized["metadata"]["updated_at"] = timestamp

    with pytest.raises(jsonschema.ValidationError, match="is not a 'date-time'"):
        ingestion_validate.validate_conversation(normalized)


@pytest.mark.parametrize(
    "timestamp",
    ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00+01:30"],
)
def test_validate_conversation_accepts_rfc3339_datetimes(timestamp: str) -> None:
    normalized = mvp_ingestion.normalize_conversation_json(_valid_conversation())
    normalized["metadata"]["updated_at"] = timestamp

    ingestion_validate.validate_conversation(normalized)


def test_ingest_messages_rejects_non_string_source() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["source"] = {"bad": "source"}

    with pytest.raises(ValueError, match="source must be a string"):
        mvp_ingestion.ingest_messages(conversation)


def test_strict_raw_transcript_ingestion() -> None:
    metadata, vectors = _configure_stubs()

    result = mvp_ingestion.ingest_messages(
        "User: Remember the GPU plan.\nAssistant: Stored.",
        strict_transcript=True,
    )

    assert result["status"] == "ok"
    assert result["embedded_chunks"] == 2
    stored = metadata.by_id[result["id"]]
    assert stored["messages"][0]["role"] == "user"
    assert len(vectors.rows) == 2


def test_token_chunking_splits_long_messages_with_overlap() -> None:
    metadata, vectors = _configure_stubs(
        chunking_strategy="token",
        chunking_max_tokens=3,
        chunking_overlap_tokens=1,
    )
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "alpha beta gamma delta epsilon"},
    ]

    result = mvp_ingestion.ingest_messages(conversation)

    assert result["embedded_chunks"] == 2
    assert result["chunks"] == 2
    assert [row["chunk_index"] for row in vectors.rows] == [0, 1]
    assert [row["text"] for row in vectors.rows] == [
        "alpha beta gamma",
        "gamma delta epsilon",
    ]
    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    index_chunks = stored["metadata"][MetadataField.INDEX_CHUNKS.value]
    assert [chunk["chunk_index"] for chunk in index_chunks] == [
        0,
        1,
    ]
    assert {chunk[IndexChunkField.INDEX_STATE.value] for chunk in index_chunks} == {
        IndexState.INDEXED.value
    }


def test_message_chunking_splits_long_messages_without_crossing_boundaries() -> None:
    metadata, vectors = _configure_stubs(
        chunking_strategy="message",
        chunking_max_tokens=3,
        chunking_overlap_tokens=1,
    )
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "alpha beta gamma delta epsilon"},
        {"role": "assistant", "text": "zeta eta theta iota"},
    ]

    result = mvp_ingestion.ingest_messages(conversation)

    assert result["embedded_chunks"] == 4
    assert [row["text"] for row in vectors.rows] == [
        "alpha beta gamma",
        "gamma delta epsilon",
        "zeta eta theta",
        "theta iota",
    ]
    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    index_chunks = stored["metadata"][MetadataField.INDEX_CHUNKS.value]
    assert [chunk[IndexChunkField.ROLE.value] for chunk in index_chunks] == [
        "user",
        "user",
        "assistant",
        "assistant",
    ]


def test_token_chunking_append_continues_chunk_indexes() -> None:
    metadata, vectors = _configure_stubs(
        allow_trusted_appends=True,
        chunking_strategy="token",
        chunking_max_tokens=3,
        chunking_overlap_tokens=1,
    )
    base = _valid_conversation()
    base["messages"] = [
        {"role": "user", "text": "alpha beta gamma delta epsilon"},
    ]
    mvp_ingestion.ingest_messages(base)

    longer = _valid_conversation()
    longer["messages"] = [
        {"role": "user", "text": "alpha beta gamma delta epsilon"},
        {"role": "assistant", "text": "zeta eta theta iota kappa"},
    ]
    result = mvp_ingestion.ingest_messages(longer)

    assert result["embedded_chunks"] == 2
    assert [row["chunk_index"] for row in vectors.rows] == [0, 1, 2, 3]
    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    index_chunks = stored["metadata"][MetadataField.INDEX_CHUNKS.value]
    assert [chunk["chunk_index"] for chunk in index_chunks] == [
        0,
        1,
        2,
        3,
    ]
    assert {chunk[IndexChunkField.INDEX_STATE.value] for chunk in index_chunks} == {
        IndexState.INDEXED.value
    }


def test_retrieve_returns_indexed_chunk_state_after_insert() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "QA_INDEX_STATE retrieve should show indexed chunks."}
    ]

    result = mvp_ingestion.ingest_messages(conversation)
    retrieved = mvp_ingestion.retrieve(result["id"])

    assert retrieved is not None
    index_chunks = retrieved["metadata"][MetadataField.INDEX_CHUNKS.value]
    assert index_chunks
    assert {chunk[IndexChunkField.INDEX_STATE.value] for chunk in index_chunks} == {
        IndexState.INDEXED.value
    }


def test_retrieve_repairs_legacy_pending_index_manifest_from_vector_rows() -> None:
    metadata, vectors = _configure_stubs()
    conversation = _valid_conversation()
    memory_id = str(conversation["id"])
    chunk_id = f"{memory_id}:0:sha256:{'a' * 64}"
    conversation["metadata"][MetadataField.INDEX_CHUNKS.value] = [
        {
            IndexChunkField.CHUNK_INDEX.value: 0,
            IndexChunkField.MESSAGE_HASH.value: "sha256:" + "a" * 64,
            IndexChunkField.ROLE.value: "user",
            IndexChunkField.TEXT.value: "Legacy indexed chunk text.",
            IndexChunkField.INDEX_STATE.value: IndexState.PENDING.value,
        }
    ]
    metadata.insert(conversation)
    vectors.rows = [
        {
            "memory_id": memory_id,
            "chunk_id": chunk_id,
            "chunk_index": 0,
            "role": "user",
            "text": "Legacy indexed chunk text.",
            "vector": [1.0, 0.0],
        }
    ]

    retrieved = mvp_ingestion.retrieve(memory_id)

    assert retrieved is not None
    index_chunks = retrieved["metadata"][MetadataField.INDEX_CHUNKS.value]
    assert index_chunks == [
        {
            IndexChunkField.CHUNK_INDEX.value: 0,
            IndexChunkField.MESSAGE_HASH.value: "sha256:" + "a" * 64,
            IndexChunkField.ROLE.value: "user",
            IndexChunkField.TEXT.value: "Legacy indexed chunk text.",
            IndexChunkField.INDEX_STATE.value: IndexState.INDEXED.value,
            IndexChunkField.CHUNK_ID.value: chunk_id,
        }
    ]


def test_ingest_messages_invalid_json_raises() -> None:
    _configure_stubs()
    invalid = _valid_conversation()
    del invalid["messages"]

    try:
        mvp_ingestion.ingest_messages(invalid)
        assert False, "Expected validation error"
    except (jsonschema.ValidationError, ValueError):
        assert True


def test_search_and_retrieve() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    mvp_ingestion.ingest_messages(conversation)

    search_result = mvp_ingestion.search(query="hello", top_k=5)
    retrieved = mvp_ingestion.retrieve("d9fd4c95-9cb3-4fd5-b967-3027f8863210")

    assert search_result["status"] == "ok"
    assert len(search_result["results"]) >= 1
    assert retrieved is not None
    assert retrieved["id"] == "d9fd4c95-9cb3-4fd5-b967-3027f8863210"


def test_search_filters_low_confidence_vector_matches() -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.5, retrieval_keyword_enabled=False)
    conversation = _valid_conversation()
    mvp_ingestion.ingest_messages(conversation)

    search_result = mvp_ingestion.search(query="unrelated", top_k=5)

    assert [row["score"] for row in search_result["results"]] == [0.0]


def test_search_recovers_exact_keyword_matches_without_vector_candidate() -> None:
    metadata, vectors = _configure_stubs(retrieval_vector_score_threshold=0.5)
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "rareterm deployment note"}]
    metadata.insert(conversation)
    vectors.rows = []

    search_result = mvp_ingestion.search(query="rareterm", top_k=5)

    assert search_result["results"][0]["id"] == conversation["id"]
    assert search_result["results"][0]["text"] == "rareterm deployment note"


def test_search_uses_metadata_summary_without_returning_summary_as_chunk_text() -> None:
    metadata, vectors = _configure_stubs(retrieval_vector_score_threshold=0.5)
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "We discussed deployment notes."}]
    conversation["metadata"]["summary"] = "Includes the phosphor-scheduler rollout decision."
    metadata.insert(conversation)
    vectors.rows = []

    search_result = mvp_ingestion.search(query="phosphor-scheduler", top_k=5)

    assert search_result["results"][0]["id"] == conversation["id"]
    assert search_result["results"][0]["text"] == "We discussed deployment notes."
    assert search_result["results"][0]["conversation"]["metadata"]["summary"] == (
        "Includes the phosphor-scheduler rollout decision."
    )


def test_search_metadata_rerank_prefers_matching_tags() -> None:
    metadata, vectors = _configure_stubs(retrieval_metadata_weight=2.0)
    generic = _valid_conversation()
    generic["id"] = "11111111-1111-4111-8111-111111111111"
    generic["messages"] = [{"role": "user", "text": "general hardware note"}]
    tagged = _valid_conversation()
    tagged["id"] = "22222222-2222-4222-8222-222222222222"
    tagged["messages"] = [{"role": "user", "text": "driver troubleshooting note"}]
    tagged["metadata"]["tags"] = ["gpu"]
    metadata.insert(generic)
    metadata.insert(tagged)
    vectors.rows = [
        {
            "memory_id": generic["id"],
            "chunk_index": 0,
            "role": "user",
            "text": "general hardware note",
        },
        {
            "memory_id": tagged["id"],
            "chunk_index": 0,
            "role": "user",
            "text": "driver troubleshooting note",
        },
    ]

    search_result = mvp_ingestion.search(query="gpu", top_k=2)

    assert search_result["results"][0]["id"] == tagged["id"]
    assert "_ranking_score" not in search_result["results"][0]


def test_search_metadata_rerank_uses_auto_tags() -> None:
    metadata, vectors = _configure_stubs(retrieval_metadata_weight=2.0)
    generic = _valid_conversation()
    generic["id"] = "11111111-1111-4111-8111-111111111111"
    generic["messages"] = [{"role": "user", "text": "general project note"}]
    tagged = _valid_conversation()
    tagged["id"] = "22222222-2222-4222-8222-222222222222"
    tagged["source"] = "codex"
    tagged["messages"] = [{"role": "user", "text": "driver troubleshooting note"}]
    tagged["metadata"]["auto_tags"] = ["gpu"]
    tagged["metadata"]["tag_sources"] = {"gpu": ["topic"]}
    metadata.insert(generic)
    metadata.insert(tagged)
    vectors.rows = [
        {
            "memory_id": generic["id"],
            "chunk_index": 0,
            "role": "user",
            "text": "general project note",
        },
        {
            "memory_id": tagged["id"],
            "chunk_index": 0,
            "role": "user",
            "text": "driver troubleshooting note",
        },
    ]

    search_result = mvp_ingestion.search(query="gpu", top_k=2)

    assert search_result["results"][0]["id"] == tagged["id"]


def test_graph_retrieval_disabled_preserves_search_shape() -> None:
    metadata, vectors = _configure_stubs(
        graph_enabled=True,
        retrieval_keyword_enabled=False,
        retrieval_graph_enabled=False,
    )
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "Velvet Lantern uses PGVector."}]
    mvp_ingestion.ingest_messages(conversation)
    vectors.rows = []

    result = mvp_ingestion.search("Velvet Lantern PGVector", top_k=5)

    assert result == {"status": "ok", "results": []}
    assert metadata._graph_relationships


def test_graph_retrieval_requires_quality_gate() -> None:
    _configure_stubs(
        graph_enabled=True,
        retrieval_keyword_enabled=False,
        retrieval_graph_enabled=True,
        retrieval_graph_quality_gate_passed=False,
    )
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "Velvet Lantern uses PGVector."}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.search("Velvet Lantern PGVector", top_k=5)

    assert "diagnostics" not in result


def test_graph_retrieval_expands_candidates_after_quality_gate() -> None:
    metadata, vectors = _configure_stubs(
        graph_enabled=True,
        retrieval_keyword_enabled=False,
        retrieval_graph_enabled=True,
        retrieval_graph_quality_gate_passed=True,
    )
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "Velvet Lantern uses PGVector."}]
    mvp_ingestion.ingest_messages(conversation)
    vectors.rows = []

    result = mvp_ingestion.search("Velvet Lantern PGVector", top_k=5)

    assert result["results"][0]["id"] == conversation["id"]
    assert result["diagnostics"]["graph"]["candidate_count"] == 1
    assert result["diagnostics"]["graph"]["influenced_ids"] == [conversation["id"]]
    assert "_graph_relationship_id" not in result["results"][0]
    assert metadata._graph_relationships


def test_graph_backed_ask_keeps_direct_memory_answer_shape() -> None:
    _configure_stubs(
        graph_enabled=True,
        retrieval_keyword_enabled=False,
        retrieval_graph_enabled=True,
        retrieval_graph_quality_gate_passed=True,
    )
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "Velvet Lantern uses PGVector."}]
    mvp_ingestion.ingest_messages(conversation)
    mvp_ingestion._runtime().vector_store.rows = []

    result = mvp_ingestion.ask("Which tool does Velvet Lantern use?", top_k=5)

    assert result["answer_basis"] == "direct_memory"
    assert result["provenance"]
    assert result["confidence_reason"] == "Answer built from ranked retrieved conversation chunks."


def test_advanced_scoring_can_rerank_with_bounded_explanation() -> None:
    metadata, vectors = _configure_stubs(
        retrieval_metadata_weight=0.0,
        retrieval_keyword_weight=0.0,
        retrieval_advanced_scoring_enabled=True,
    )
    pinned = _valid_conversation()
    pinned["id"] = "11111111-1111-4111-8111-111111111111"
    pinned["messages"] = [{"role": "user", "text": "gpu setup note"}]
    pinned["metadata"]["advanced_memory"] = {"pinned": True, "importance": 1.0, "access_count": 4}
    ordinary = _valid_conversation()
    ordinary["id"] = "22222222-2222-4222-8222-222222222222"
    ordinary["messages"] = [{"role": "user", "text": "gpu setup note"}]
    metadata.insert(pinned)
    metadata.insert(ordinary)
    vectors.search = lambda query_vector, top_k=5: [  # type: ignore[method-assign]
        {"memory_id": ordinary["id"], "chunk_index": 0, "role": "user", "text": "gpu setup note", "score": 0.2},
        {"memory_id": pinned["id"], "chunk_index": 0, "role": "user", "text": "gpu setup note", "score": 0.21},
    ][:top_k]

    result = mvp_ingestion.search("gpu setup", top_k=2)

    assert result["results"][0]["id"] == pinned["id"]
    explanation = result["results"][0]["ranking_explanation"]["advanced_memory"]
    assert explanation["pinned"] is True
    assert explanation["importance"] == 1.0


def test_invalid_advanced_scoring_metadata_does_not_break_search() -> None:
    metadata, vectors = _configure_stubs(retrieval_advanced_scoring_enabled=True)
    conversation = _valid_conversation()
    conversation["metadata"]["advanced_memory"] = {"raw_payload": "ignored"}
    metadata.insert(conversation)
    vectors.rows = [
        {"memory_id": conversation["id"], "chunk_index": 0, "role": "user", "text": "gpu note", "score": 0.1}
    ]

    result = mvp_ingestion.search("gpu", top_k=1)

    assert result["results"][0]["id"] == conversation["id"]
    assert "ranking_explanation" not in result["results"][0]


def test_search_filters_by_thread_id() -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.0)
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["metadata"]["thread_id"] = "thread-a"
    first["messages"] = [{"role": "user", "text": "shared release note amber"}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["metadata"]["thread_id"] = "thread-b"
    second["messages"] = [{"role": "user", "text": "shared release note cobalt"}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    search_result = mvp_ingestion.search("shared release", top_k=5, thread_id="thread-b")

    assert [row["id"] for row in search_result["results"]] == [second["id"]]
    assert "cobalt" in search_result["results"][0]["text"]


def test_search_filters_unfinished_handoff_memories() -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.0)
    handoff = _valid_conversation()
    handoff["id"] = "11111111-1111-4111-8111-111111111111"
    handoff["messages"] = [{"role": "user", "text": "Continue the shared release work"}]
    handoff["metadata"]["handoff_at"] = "2026-01-03T17:00:00Z"
    completed = _valid_conversation()
    completed["id"] = "22222222-2222-4222-8222-222222222222"
    completed["messages"] = [{"role": "user", "text": "Completed the shared release work"}]
    mvp_ingestion.ingest_messages(handoff)
    mvp_ingestion.ingest_messages(completed)

    result = mvp_ingestion.search("shared release", top_k=5, handoff_only=True)

    assert [row["id"] for row in result["results"]] == [handoff["id"]]
    assert result["results"][0]["conversation"]["metadata"]["handoff_at"] == (
        "2026-01-03T17:00:00Z"
    )


def test_search_filters_handoffs_by_optional_source_provenance() -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.0)
    codex = _valid_conversation()
    codex["id"] = "11111111-1111-4111-8111-111111111111"
    codex["messages"] = [{"role": "user", "text": "shared release from codex"}]
    codex["metadata"].update(
        {
            "handoff_at": "2026-01-03T17:00:00Z",
            "source_client": "codex-cli",
            "source_session_id": "codex-session-1",
        }
    )
    opencode = _valid_conversation()
    opencode["id"] = "22222222-2222-4222-8222-222222222222"
    opencode["messages"] = [{"role": "user", "text": "shared release from opencode"}]
    opencode["metadata"].update(
        {
            "handoff_at": "2026-01-03T18:00:00Z",
            "source_client": "opencode",
            "source_session_id": "opencode-session-1",
        }
    )
    mvp_ingestion.ingest_messages(codex)
    mvp_ingestion.ingest_messages(opencode)

    by_client = mvp_ingestion.search(
        "shared release", top_k=5, handoff_only=True, source_client="codex-cli"
    )
    by_session = mvp_ingestion.ask(
        "shared release",
        top_k=5,
        handoff_only=True,
        source_session_id="opencode-session-1",
    )

    assert [row["id"] for row in by_client["results"]] == [codex["id"]]
    assert [row["id"] for row in by_session["results"]] == [opencode["id"]]
    assert by_client["results"][0]["conversation"]["metadata"]["source_client"] == (
        "codex-cli"
    )


def test_search_threads_mode_groups_results_by_thread() -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.0)
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["metadata"]["thread_id"] = "shared-thread"
    first["messages"] = [{"role": "user", "text": "gpu alpha"}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["metadata"]["thread_id"] = "shared-thread"
    second["messages"] = [{"role": "user", "text": "gpu beta"}]
    third = _valid_conversation()
    third["id"] = "33333333-3333-4333-8333-333333333333"
    third["metadata"]["thread_id"] = "other-thread"
    third["messages"] = [{"role": "user", "text": "gpu gamma"}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)
    mvp_ingestion.ingest_messages(third)

    search_result = mvp_ingestion.search("gpu", top_k=5, result_mode="threads")

    assert [row["thread_id"] for row in search_result["results"]] == [
        "shared-thread",
        "other-thread",
    ]
    assert search_result["results"][0]["thread_conversation_ids"] == [
        first["id"],
        second["id"],
    ]
    assert search_result["results"][0]["thread_conversation_count"] == 2


def test_ask_applies_conversation_filters_before_answering() -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.0)
    codex = _valid_conversation()
    codex["source"] = "codex"
    codex["messages"] = [{"role": "user", "text": "The release codename is Amber."}]
    codex["metadata"]["tags"] = ["release"]
    opencode = _valid_conversation()
    opencode["id"] = "22222222-2222-4222-8222-222222222222"
    opencode["source"] = "opencode"
    opencode["timestamp"] = "2026-01-02T00:00:00Z"
    opencode["messages"] = [{"role": "user", "text": "The release codename is Cobalt."}]
    opencode["metadata"]["tags"] = ["release", "shared"]
    mvp_ingestion.ingest_messages(codex)
    mvp_ingestion.ingest_messages(opencode)

    result = mvp_ingestion.ask(
        "What is the release codename?",
        top_k=5,
        source="opencode",
        date_from="2026-01-02T00:00:00Z",
        tags=["shared"],
    )

    assert result["status"] == "ok"
    assert result["results"] == []
    assert result["answer_basis"] == "fact_layer"
    assert result["latest"]["value"] == "Cobalt"
    assert result["latest"]["author"] == "opencode"
    assert "Cobalt" in result["answer"]
    assert "Amber" not in result["answer"]


def test_ask_returns_bounded_cited_historical_user_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.0)

    def historical_conversation(
        memory_id: str,
        *,
        source: str,
        timestamp: str,
        thread_id: str,
        messages: list[dict[str, str]],
    ) -> dict[str, Any]:
        conversation = _valid_conversation()
        conversation.update(
            {
                "id": memory_id,
                "source": source,
                "timestamp": timestamp,
                "messages": messages,
            }
        )
        conversation["metadata"]["thread_id"] = thread_id
        return conversation

    in_range = historical_conversation(
        "11111111-1111-4111-8111-111111111111",
        source="hermes",
        timestamp="2026-08-24T10:00:00Z",
        thread_id="hermes-august",
        messages=[
            {"role": "user", "text": "What does Hermes think about my project?"},
            {"role": "assistant", "text": "The assistant answer must not be returned."},
            {"role": "user", "text": "Which release marker should I use?"},
        ],
    )
    duplicate = historical_conversation(
        "22222222-2222-4222-8222-222222222222",
        source="hermes",
        timestamp="2026-08-25T10:00:00Z",
        thread_id="hermes-august",
        messages=[
            {"role": "user", "text": "What does Hermes think about my project?"},
        ],
    )
    out_of_range = historical_conversation(
        "33333333-3333-4333-8333-333333333333",
        source="hermes",
        timestamp="2026-07-24T10:00:00Z",
        thread_id="hermes-july",
        messages=[{"role": "user", "text": "Out-of-range Hermes question?"}],
    )
    wrong_source = historical_conversation(
        "44444444-4444-4444-8444-444444444444",
        source="codex",
        timestamp="2026-08-24T10:00:00Z",
        thread_id="codex-august",
        messages=[{"role": "user", "text": "Wrong-source project question?"}],
    )
    for conversation in (in_range, duplicate, out_of_range, wrong_source):
        mvp_ingestion.ingest_messages(conversation)

    monkeypatch.setattr(
        mvp_ingestion,
        "_answer_from_facts",
        lambda *args, **kwargs: pytest.fail("historical intent must skip fact projection"),
    )
    result = mvp_ingestion.ask(
        "What was I asking Hermes three months ago?",
        top_k=5,
        _now=datetime(2026, 11, 27, 15, 30, tzinfo=UTC),
    )

    assert [item["text"] for item in result["answer"]] == [
        "What does Hermes think about my project?",
        "Which release marker should I use?",
    ]
    assert all(row["role"] == "user" for row in result["results"])
    assert len(result["citations"]) == 2
    assert result["citations"][0] == {
        "id": in_range["id"],
        "chunk_index": 0,
        "source": "hermes",
        "timestamp": "2026-08-24T10:00:00Z",
        "thread_id": "hermes-august",
    }
    assert result["interpreted_scope"] == {
        "source": "hermes",
        "date_from": "2026-08-01T00:00:00Z",
        "date_to": "2026-08-31T23:59:59.999999Z",
        "intent": "historical_user_questions",
    }


def test_historical_ask_does_not_broaden_empty_interpreted_scope() -> None:
    _configure_stubs(retrieval_vector_score_threshold=0.0)
    conversation = _valid_conversation()
    conversation["source"] = "codex"
    conversation["timestamp"] = "2026-08-24T10:00:00Z"
    conversation["messages"] = [{"role": "user", "text": "A distractor question?"}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask(
        "What was I asking Hermes three months ago?",
        _now=datetime(2026, 11, 27, 15, 30, tzinfo=UTC),
    )

    assert result["answer"] == []
    assert result["citations"] == []
    assert result["answer_basis"] == "not_found"
    assert result["interpreted_scope"]["source"] == "hermes"
    assert result["interpreted_scope"]["date_from"] == "2026-08-01T00:00:00Z"


def test_search_pushes_trusted_project_scope_before_vector_top_k() -> None:
    metadata, vectors = _configure_stubs(retrieval_keyword_enabled=False)
    vectors.supports_filters = True
    for index in range(120):
        _seed_vector_candidate(
            metadata,
            vectors,
            memory_id=f"distractor-{index}",
            project_id="project-b",
            source="manual",
            text="needle distractor",
        )
    _seed_vector_candidate(
        metadata,
        vectors,
        memory_id="target",
        project_id="local-default",
        source="manual",
        text="needle target",
    )

    result = mvp_ingestion.search("needle", top_k=1)

    assert [row["id"] for row in result["results"]] == ["target"]
    assert vectors.last_filters is not None
    assert vectors.last_filters.equals == {"project_id": "local-default"}
    assert vectors.search_limits == [3]
    assert mvp_ingestion.runtime_health()["vector_filtering"] == {
        "pushdown_supported": True,
        "supported_fields": ["owner_id", "project_id"],
        "residual_fallback": "bounded_adaptive_oversampling",
        "max_fallback_candidates": 1000,
    }


def test_search_adaptively_expands_for_unsupported_residual_filter() -> None:
    metadata, vectors = _configure_stubs(retrieval_keyword_enabled=False)
    vectors.supports_filters = True
    for index in range(120):
        _seed_vector_candidate(
            metadata,
            vectors,
            memory_id=f"distractor-{index}",
            project_id="local-default",
            source="other",
            text="needle distractor",
        )
    _seed_vector_candidate(
        metadata,
        vectors,
        memory_id="target",
        project_id="local-default",
        source="manual",
        text="needle target",
    )

    result = mvp_ingestion.search(
        "needle",
        top_k=1,
        source="manual",
    )

    assert [row["id"] for row in result["results"]] == ["target"]
    diagnostics = result["diagnostics"]["vector_filtering"]
    assert diagnostics["pushed_fields"] == ["project_id"]
    assert diagnostics["residual_fields"] == ["memory_status", "source"]
    assert diagnostics["fallback_active"] is True
    assert vectors.search_limits[-1] > 100


def _seed_vector_candidate(
    metadata: StubMetadataStore,
    vectors: StubVectorStore,
    *,
    memory_id: str,
    project_id: str,
    source: str,
    text: str,
) -> None:
    metadata.by_id[memory_id] = {
        "id": memory_id,
        "source": source,
        "timestamp": "2026-01-01T00:00:00Z",
        "messages": [{"role": "user", "text": text}],
        "metadata": {"project_id": project_id},
    }
    vectors.rows.append(
        {
            "memory_id": memory_id,
            "project_id": project_id,
            "owner_id": "",
            "chunk_id": f"{memory_id}:0",
            "chunk_index": 0,
            "message_hash": "",
            "role": "user",
            "text": text,
            "vector": [1.0, 0.0],
        }
    )


def test_group_conversation_results_keeps_nearby_chunks_together() -> None:
    rows = [
        {"id": "conversation-a", "score": 0.01, "chunk_index": 0, "text": "a0"},
        {"id": "conversation-b", "score": 0.05, "chunk_index": 0, "text": "b0"},
        {"id": "conversation-a", "score": 0.20, "chunk_index": 1, "text": "a1"},
    ]

    grouped = mvp_ingestion.group_conversation_results(rows)

    assert [row["id"] for row in grouped] == [
        "conversation-a",
        "conversation-a",
        "conversation-b",
    ]
    assert grouped[0]["conversation_score"] == 0.01
    assert grouped[1]["conversation_score"] == 0.01
    assert grouped[0]["conversation_match_count"] == 2
    assert grouped[1]["conversation_match_count"] == 2


def test_group_conversation_results_keeps_distant_chunks_in_score_order() -> None:
    rows = [
        {"id": "conversation-a", "score": 0.01, "chunk_index": 0, "text": "a0"},
        {"id": "conversation-b", "score": 0.05, "chunk_index": 0, "text": "b0"},
        {"id": "conversation-a", "score": 0.50, "chunk_index": 1, "text": "a1"},
    ]

    grouped = mvp_ingestion.group_conversation_results(rows)

    assert [row["id"] for row in grouped] == [
        "conversation-a",
        "conversation-b",
        "conversation-a",
    ]
    assert grouped[2]["conversation_score"] == 0.01
    assert grouped[2]["conversation_match_count"] == 2


def test_search_compact_mode_groups_repeated_chunks_by_conversation() -> None:
    metadata, vectors = _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [{"role": "user", "text": "gpu alpha"}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["messages"] = [{"role": "user", "text": "gpu beta"}]
    metadata.insert(first)
    metadata.insert(second)
    vectors.rows = [
        {"memory_id": first["id"], "chunk_index": 0, "role": "user", "text": "gpu alpha"},
        {"memory_id": first["id"], "chunk_index": 1, "role": "user", "text": "gpu alpha detail"},
        {"memory_id": second["id"], "chunk_index": 0, "role": "user", "text": "gpu beta"},
    ]

    result = mvp_ingestion.search("gpu", top_k=2, result_mode="compact")

    assert [row["id"] for row in result["results"]] == [first["id"], second["id"]]
    assert result["results"][0]["matching_chunks"] == 2
    assert len(result["results"][0]["evidence_chunks"]) == 2


def test_ask_direct_memory_returns_structured_chunk_evidence() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "rareterm deployment note"}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("rareterm", top_k=1)

    assert result["answer_basis"] == "direct_memory"
    assert result["answer"] == "rareterm deployment note"
    assert "Based on stored memory" not in result["answer"]
    assert "- [" not in result["answer"]
    assert result["confidence_reason"] == "Answer built from ranked retrieved conversation chunks."
    assert result["evidence"][0]["type"] == "chunk"
    assert result["evidence"][0]["conversation_id"] == conversation["id"]
    assert result["structured_evidence"]["facts"] == []
    assert result["structured_evidence"]["results"] == result["results"]


def test_ask_direct_memory_uses_best_snippet() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [{"role": "user", "text": "rareterm clean answer"}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["messages"] = [
        {"role": "user", "text": "rareterm extra evidence should stay in results only"}
    ]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.ask("rareterm", top_k=2)

    assert result["answer_basis"] == "direct_memory"
    assert result["answer"] == "rareterm clean answer"
    assert len(result["results"]) == 2


def test_ask_handoff_returns_cited_structured_packet() -> None:
    _configure_stubs()
    messages = (
        "handoffsample Decision: keep the public API additive",
        "handoffsample Changed files: memory/api/server.py, tests/unit/test_api.py",
        "handoffsample Validation: uv run pytest tests/unit -q",
        "handoffsample Next step: open the pull request",
    )
    for index, text in enumerate(messages, start=1):
        conversation = _valid_conversation()
        conversation["id"] = f"00000000-0000-4000-8000-{index:012d}"
        conversation["source"] = "codex"
        conversation["timestamp"] = f"2026-09-{index:02d}T10:00:00Z"
        conversation["messages"] = [{"role": "assistant", "text": text}]
        mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask(
        "what was happening with handoffsample?",
        top_k=10,
        result_mode="handoff",
        max_context_tokens=500,
    )

    packet = result["handoff"]
    assert result["answer_basis"] == "handoff"
    assert packet["source_agent"] == "codex"
    assert packet["status"] == "active"
    assert packet["decisions"][0]["citations"]
    assert {item["path"] for item in packet["changed_files"]} == {
        "memory/api/server.py",
        "tests/unit/test_api.py",
    }
    assert packet["validation"][0]["citations"]
    assert packet["next_steps"][0]["citations"]
    assert packet["context_tokens_used"] <= packet["context_token_budget"]
    assert all(item["memory_id"] for item in packet["citations"])


def test_ask_handoff_returns_evidence_only_resume_hint_under_default_budget() -> None:
    _configure_stubs()
    first_timestamp = datetime.now(UTC).replace(microsecond=0) - timedelta(days=4)
    messages = (
        "resumehint Goal: publish the release",
        "resumehint Confirmed progress: package and documentation checks passed",
        "resumehint Blocker: waiting for reviewer approval",
        "resumehint Next step: request the final review",
    )
    for index, text in enumerate(messages, start=1):
        conversation = _valid_conversation()
        conversation["id"] = f"10000000-0000-4000-8000-{index:012d}"
        conversation["timestamp"] = (
            (first_timestamp + timedelta(days=index)).isoformat().replace("+00:00", "Z")
        )
        conversation["messages"] = [{"role": "assistant", "text": text}]
        mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask(
        "what should happen with resumehint?", top_k=10, result_mode="handoff"
    )

    packet = result["handoff"]
    hint = packet["resume_hint"]
    assert packet["context_token_budget"] == 512
    assert packet["context_tokens_used"] <= 512
    assert hint["objective"]["text"] == "publish the release"
    assert hint["confirmed_progress"][0]["citations"]
    assert hint["blocker"]["citations"]
    assert hint["immediate_next_action"]["citations"]
    assert hint["evidence_state"] == "current"
    assert hint["stale"] is False
    assert hint["incomplete"] is False


def test_ask_handoff_marks_stale_and_unsupported_hints_explicitly() -> None:
    _configure_stubs()
    stale = _valid_conversation()
    stale["timestamp"] = "2025-01-01T00:00:00Z"
    stale["messages"] = [
        {"role": "assistant", "text": "stalehint Goal: migrate storage"},
        {"role": "assistant", "text": "stalehint Next step: rerun migration checks"},
    ]
    mvp_ingestion.ingest_messages(stale)

    stale_result = mvp_ingestion.ask("stalehint", result_mode="handoff")
    stale_hint = stale_result["handoff"]["resume_hint"]
    assert stale_hint["evidence_state"] == "stale"
    assert stale_hint["stale"] is True
    assert "memory_ask" in stale_hint["regeneration_hint"]

    _configure_stubs(retrieval_vector_score_threshold=999.0, retrieval_keyword_enabled=False)
    unsupported = mvp_ingestion.ask("unsupported hint", result_mode="handoff")
    unsupported_hint = unsupported["handoff"]["resume_hint"]
    assert unsupported_hint["evidence_state"] == "unsupported"
    assert unsupported_hint["objective"] is None
    assert unsupported_hint["immediate_next_action"] is None
    assert unsupported["handoff"]["goal"]["citations"] == []


def test_normal_ask_mode_remains_without_resume_hint() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "normalmode answer"}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("normalmode", result_mode="chunks")

    assert result["answer_basis"] == "direct_memory"
    assert "handoff" not in result
    assert "resume_hint" not in result


def test_ask_handoff_redacts_secrets_and_reports_budget_truncation() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {
            "role": "assistant",
            "text": "budgethandoff Next step: deploy with api_key=super-secret " + "detail " * 200,
        }
    ]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask(
        "budgethandoff status",
        result_mode="handoff",
        max_context_tokens=20,
    )

    rendered = json.dumps(result)
    assert "super-secret" not in rendered
    assert "api_key=***" in rendered
    assert result["handoff"]["context_tokens_used"] <= 20
    assert result["handoff"]["context_truncated"] is True
    assert any("token budget" in note for note in result["handoff"]["completeness_notes"])


def test_handoff_packet_redacts_command_config_and_environment_secrets() -> None:
    secret_values = ("command-secret", "config-secret", "environment-secret")
    text = (
        "Next step: curl -H 'Authorization: Bearer command-secret' /deploy; "
        "config password=config-secret; OPENAI_API_KEY=environment-secret"
    )
    result = mvp_ingestion._handoff_ask_result(
        question="What should happen next?",
        matches=[
            {
                "id": "11111111-1111-4111-8111-111111111111",
                "chunk_index": 0,
                "score": 1.0,
                "text": text,
                "conversation": {
                    "id": "11111111-1111-4111-8111-111111111111",
                    "source": "codex",
                    "timestamp": "2026-09-30T12:00:00Z",
                    "messages": [{"role": "assistant", "text": text}],
                    "metadata": {},
                },
            }
        ],
        project_id="project-a",
        thread_id=None,
        token_budget=200,
        encoding="cl100k_base",
    )

    rendered = json.dumps(result)
    assert all(secret not in rendered for secret in secret_values)
    assert "Authorization: Bearer ***" in rendered
    assert "password=***" in rendered
    assert "OPENAI_API_KEY=***" in rendered


def test_handoff_audit_events_exclude_payload_session_and_private_paths() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    private_path = "C:/Users/alice/private-workspace/release-notes.md"
    provider_session = "provider-private-session-123"
    conversation["messages"] = [
        {"role": "assistant", "text": f"Changed file: {private_path}"}
    ]
    conversation["metadata"].update(
        {
            "handoff_at": "2026-09-30T12:00:00Z",
            "save_intent": "explicit_user_request",
            "source_session_id": provider_session,
        }
    )

    inserted = mvp_ingestion.ingest_messages(conversation, owner_id="owner-a")
    mvp_ingestion.retrieve(inserted["id"], owner_id="owner-a")
    mvp_ingestion.search("release notes", owner_id="owner-a", handoff_only=True)

    events = [
        event
        for event in getattr(metadata, "_audit_events")
        if event["event_type"] in {"memory.inserted", "memory.retrieved", "memory.searched"}
    ]
    rendered = json.dumps(events)
    assert {event["event_type"] for event in events} == {
        "memory.inserted",
        "memory.retrieved",
        "memory.searched",
    }
    assert all(event["outcome"] == "ok" for event in events)
    assert inserted["id"] in rendered
    assert provider_session not in rendered
    assert private_path not in rendered
    assert conversation["messages"][0]["text"] not in rendered


def test_ask_handoff_empty_result_has_valid_low_confidence_packet() -> None:
    _configure_stubs(retrieval_vector_score_threshold=999.0, retrieval_keyword_enabled=False)

    result = mvp_ingestion.ask("missing handoff", result_mode="handoff")

    packet = result["handoff"]
    assert packet["citations"] == []
    assert packet["summary"] == []
    assert packet["confidence"] == "none"
    assert packet["goal"]["citations"] == []


def test_ask_no_hit_returns_empty_structured_evidence() -> None:
    _configure_stubs(retrieval_vector_score_threshold=999.0, retrieval_keyword_enabled=False)

    result = mvp_ingestion.ask("unmatched query", top_k=1)

    assert result["answer_basis"] == "not_found"
    assert result["confidence"] == "none"
    assert result["confidence_reason"] == "No matching memory or facts were found."
    assert result["evidence"] == []
    assert result["structured_evidence"] == {"facts": [], "results": []}


def test_ask_answers_direct_camera_question_from_fact_layer() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["metadata"]["save_intent"] = "explicit_user_request"
    conversation["metadata"]["save_intent_source"] = "codex"
    conversation["metadata"]["save_intent_evidence"] = "User asked to remember this camera."
    conversation["messages"] = [
        {"role": "user", "text": "I own a compact camera with zoom lens, cherry."}
    ]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("What camera do I own?", top_k=5)

    assert result["answer_basis"] == "fact_layer"
    assert result["confidence"] == "high"
    assert "compact camera" in result["answer"]
    assert result["facts"][0]["predicate"] == "owns_item"
    assert result["confidence_reason"] == "Extracted from a direct user statement."
    assert result["facts"][0]["source_quality"] == "direct_user_statement"
    assert result["facts"][0]["object_raw"] == result["facts"][0]["object"]
    assert result["facts"][0]["object_normalized"] == result["facts"][0]["object"]
    assert result["facts"][0]["last_confirmed_at"] == result["facts"][0]["updated_at"]
    assert result["facts"][0]["save_intent"] == "explicit_user_request"
    assert result["facts"][0]["save_intent_source"] == "codex"
    assert result["facts"][0]["qualifiers"]["save_intent_evidence"] == "User asked to remember this camera."
    assert result["evidence"][0]["type"] == "fact"
    assert result["evidence"][0]["used_in_answer"] is True
    assert result["evidence"][0]["source_quality"] == "direct_user_statement"
    assert result["evidence"][0]["save_intent"] == "explicit_user_request"
    assert result["structured_evidence"]["facts"] == result["evidence"]
    assert result["structured_evidence"]["results"] == []
    assert result["citations"][0]["source_quality"] == "direct_user_statement"
    assert result["citations"][0]["save_intent_source"] == "codex"
    assert result["citations"][0]["last_confirmed_at"] == result["facts"][0]["last_confirmed_at"]
    assert result["provenance"][0]["save_intents"] == ["explicit_user_request"]
    assert result["provenance"][0]["save_intent_sources"] == ["codex"]


@pytest.mark.parametrize(
    ("attribute", "older_value", "newer_value", "question"),
    [
        (
            "QA_GENERIC_ASK hardware adapter",
            "alpha dock",
            "beta dock",
            "Which hardware adapter should QA_GENERIC_ASK use?",
        ),
        (
            "QA_GENERIC_ASK food option",
            "apple tart",
            "miso soup",
            "What food option is stored for QA_GENERIC_ASK?",
        ),
    ],
)
def test_ask_uses_generic_fact_projection_for_unclassified_questions(
    attribute: str,
    older_value: str,
    newer_value: str,
    question: str,
) -> None:
    _configure_stubs()
    older = _valid_conversation()
    older["id"] = "11111111-1111-4111-8111-111111111111"
    older["source"] = "agent-a"
    older["timestamp"] = "2026-01-15T10:00:00Z"
    older["messages"] = [{"role": "user", "text": f"{attribute} is {older_value}."}]
    newer = _valid_conversation()
    newer["id"] = "22222222-2222-4222-8222-222222222222"
    newer["source"] = "agent-b"
    newer["timestamp"] = "2026-06-20T14:30:00Z"
    newer["messages"] = [
        {"role": "user", "text": f"{attribute} changes to {newer_value} on 2026-06-20."}
    ]
    distractor = _valid_conversation()
    distractor["id"] = "33333333-3333-4333-8333-333333333333"
    distractor["timestamp"] = "2026-07-01T00:00:00Z"
    distractor["messages"] = [
        {"role": "user", "text": "QA_GENERIC_ASK unrelated setting is copper."}
    ]
    for payload in (older, newer, distractor):
        mvp_ingestion.ingest_messages(payload)

    result = mvp_ingestion.ask(question, top_k=5)

    assert result["answer_basis"] == "fact_layer"
    assert result["answer"] == newer_value
    assert result["results"] == []
    assert result["latest"]["value"] == newer_value
    assert result["latest"]["stored_at"] == newer["timestamp"]
    assert result["latest"]["author"] == "agent-b"
    assert [entry["value"] for entry in result["fact_timeline"]] == [
        newer_value,
        older_value,
    ]
    assert {fact["subject"] for fact in result["facts"]} == {attribute}
    assert {fact["predicate"] for fact in result["facts"]} == {"description"}


def test_ask_plain_keyword_query_uses_direct_memory() -> None:
    _configure_stubs()
    payload = _valid_conversation()
    payload["source"] = "agent-a"
    payload["messages"] = [
        {"role": "user", "text": "Agent smoke memory: pytest should use MCP tools."}
    ]
    inserted = mvp_ingestion.ingest_messages(payload)

    result = mvp_ingestion.ask("pytest MCP", top_k=5)

    assert inserted["status"] == "ok"
    assert result["answer_basis"] == "direct_memory"
    assert result["results"]
    assert result["results"][0]["id"] == payload["id"]


def test_fact_from_assistant_statement_exposes_source_quality() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["title"] = "Velvet Lantern"
    conversation["messages"] = [{"role": "assistant", "text": "Velvet Lantern creator is Ada."}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("Who created Velvet Lantern?", top_k=5)

    assert result["answer_basis"] == "mixed"
    assert result["facts"][0]["source_quality"] == "assistant_statement"
    assert result["facts"][0]["confidence"] == "medium"
    assert result["facts"][0]["confidence_score"] == 0.5
    assert result["facts"][0]["confidence_reason"] == (
        "Assistant-derived evidence requires user corroboration."
    )
    assert result["structured_evidence"]["facts"]
    assert result["structured_evidence"]["results"]


def test_fact_answer_uses_normalized_object_without_rewriting_raw_value() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "My favorite holiday is aniversary."}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("What is my favorite holiday?", top_k=5)

    assert result["answer"] == "anniversary"
    assert result["facts"][0]["object_raw"] == "aniversary"
    assert result["facts"][0]["object_normalized"] == "anniversary"
    normalization = result["facts"][0]["qualifiers"]["normalization"]
    assert normalization["object_raw"] == "aniversary"
    assert normalization["object_normalized"] == "anniversary"
    assert normalization["spelling_corrections"] == [
        {"raw": "aniversary", "normalized": "anniversary"}
    ]


def test_fact_normalization_records_name_casing_qualifier() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "My name is aDA lOVELACE."}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("What is my name?", top_k=5)

    assert result["answer"] == "Ada Lovelace"
    assert result["facts"][0]["object_raw"] == "aDA lOVELACE"
    assert result["facts"][0]["object_normalized"] == "Ada Lovelace"
    assert result["facts"][0]["qualifiers"]["normalization"]["casing"] == {
        "strategy": "title_case_name",
        "raw": "aDA lOVELACE",
        "normalized": "Ada Lovelace",
    }


def test_fact_normalization_records_date_qualifier() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "My favorite anniversary is june 16th 2026."}]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("What is my favorite anniversary?", top_k=5)

    assert result["answer"] == "June 16, 2026"
    assert result["facts"][0]["object_raw"] == "june 16th 2026"
    assert result["facts"][0]["object_normalized"] == "June 16, 2026"
    assert result["facts"][0]["qualifiers"]["normalization"]["date"] == {
        "raw": "june 16th 2026",
        "normalized": "June 16, 2026",
        "precision": "day",
    }


def test_fact_correction_supersedes_old_fact() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [
        {"role": "user", "text": "I own a compact camera with zoom lens, cherry."}
    ]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["timestamp"] = "2026-01-02T00:00:00Z"
    second["messages"] = [
        {"role": "user", "text": "Actually, my compact camera is TV yellow, not cherry."}
    ]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.ask("What camera do I own?", top_k=5)
    audit = mvp_ingestion.fact_search(
        subject="user", predicate="owns_item", include_superseded=True
    )

    assert result["answer_basis"] == "fact_layer"
    assert "TV yellow" in result["answer"]
    assert "cherry" not in result["answer"]
    assert any(fact["superseded_by"] for fact in audit["results"])
    assert any(fact["superseded_at"] for fact in audit["results"] if fact["superseded_by"])
    assert result["facts"][0]["source_quality"] == "corrected_by_user"
    assert result["facts"][0]["confidence_reason"] == "Extracted from a direct user correction."
    assert result["facts"][0]["confidence_score"] == 0.98
    assert result["facts"][0]["assertion_type"] == "asserted"
    assert result["facts"][0]["validation_status"] == "validated"
    assert result["evidence"][0]["source_quality"] == "corrected_by_user"


def test_plain_favorite_correction_supersedes_old_food() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [{"role": "user", "text": "My favorite food is QA green curry."}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["timestamp"] = "2026-01-02T00:00:00Z"
    second["messages"] = [
        {"role": "user", "text": "My favorite food is QA mushroom ramen, not QA green curry."}
    ]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.ask("What is my favorite food?", top_k=5)
    stale_value_question = mvp_ingestion.ask("Do I prefer QA green curry?", top_k=5)
    active = mvp_ingestion.fact_search(subject="user", predicate="favorite_food")
    audit = mvp_ingestion.fact_search(
        subject="user",
        predicate="favorite_food",
        include_superseded=True,
    )
    descriptions = mvp_ingestion.fact_search(predicate="description")

    assert result["answer"] == "QA mushroom ramen"
    assert stale_value_question["answer_basis"] == "fact_layer"
    assert stale_value_question["answer"] == "QA mushroom ramen"
    assert stale_value_question["latest"]["value"] == "QA mushroom ramen"
    assert [fact["object"] for fact in active["results"]] == ["QA mushroom ramen"]
    assert any(fact["superseded_by"] for fact in audit["results"])
    assert all(", not " not in fact["object"] for fact in audit["results"])
    assert descriptions["results"] == []


def test_preferred_item_correction_in_one_conversation_supersedes_old_value() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["id"] = "8c844ccd-9123-4f6a-bf60-7f29ae7e4e12"
    conversation["messages"] = [
        {
            "role": "user",
            "text": "For this QA fixture only, my preferred test beverage is QA amber lime tea.",
        },
        {
            "role": "user",
            "text": (
                "Correction: my preferred test beverage is QA violet pear soda, "
                "not QA amber lime tea."
            ),
        },
    ]

    mvp_ingestion.ingest_messages(conversation)
    active = mvp_ingestion.fact_search(subject="user", predicate="favorite_test_beverage")
    audit = mvp_ingestion.fact_search(
        subject="user",
        predicate="favorite_test_beverage",
        include_superseded=True,
    )

    assert [fact["object"] for fact in active["results"]] == ["QA violet pear soda"]
    assert {fact["object"] for fact in audit["results"]} == {
        "QA amber lime tea",
        "QA violet pear soda",
    }
    assert next(
        fact for fact in audit["results"] if fact["object"] == "QA amber lime tea"
    )["superseded_by"] == active["results"][0]["id"]
    assert active["results"][0]["source_quality"] == "corrected_by_user"
    assert mvp_ingestion.fact_search(predicate="description")["results"] == []
    assert mvp_ingestion.fact_search(predicate="owns_item")["results"] == []


def test_fact_and_profile_filters_cover_status_quality_and_freshness() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [
        {"role": "user", "text": "I own a compact camera with zoom lens, cherry."}
    ]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["timestamp"] = "2026-01-02T00:00:00Z"
    second["metadata"]["save_intent"] = "user_confirmed"
    second["metadata"]["save_intent_source"] = "codex"
    second["messages"] = [
        {"role": "user", "text": "Actually, my compact camera is TV yellow, not cherry."}
    ]
    third = _valid_conversation()
    third["id"] = "33333333-3333-4333-8333-333333333333"
    third["source"] = "assistant"
    third["timestamp"] = "2026-01-03T00:00:00Z"
    third["messages"] = [{"role": "assistant", "text": "The creator is Ada Lovelace."}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)
    mvp_ingestion.ingest_messages(third)

    superseded = mvp_ingestion.fact_search(
        subject="user", predicate="owns_item", status="superseded"
    )
    profile = mvp_ingestion.profile_get(
        "user",
        predicate="owns_item",
        source_quality="corrected_by_user",
        save_intent_source="codex",
        freshness_from="2026-01-02T00:00:00Z",
    )
    assistant_facts = mvp_ingestion.fact_search(
        source="assistant",
        source_quality="assistant_statement",
        date_from="2026-01-03T00:00:00Z",
    )

    assert len(superseded["results"]) == 1
    assert superseded["results"][0]["superseded_by"]
    assert [fact["object"] for fact in profile["facts"]] == ["compact camera is TV yellow"]
    assert profile["summary"]["filters"]["save_intent_source"] == "codex"
    assert assistant_facts["results"][0]["predicate"] == "creator"


def test_fact_save_intent_filters_and_auto_save_confidence() -> None:
    _configure_stubs()
    explicit = _valid_conversation()
    explicit["id"] = "11111111-1111-4111-8111-111111111111"
    explicit["metadata"]["save_intent"] = "explicit_user_request"
    explicit["metadata"]["save_intent_source"] = "codex"
    explicit["messages"] = [{"role": "user", "text": "I own a compact camera, cherry."}]
    auto_saved = _valid_conversation()
    auto_saved["id"] = "22222222-2222-4222-8222-222222222222"
    auto_saved["metadata"]["save_intent"] = "client_auto_save"
    auto_saved["metadata"]["save_intent_source"] = "opencode"
    auto_saved["messages"] = [{"role": "user", "text": "My favorite holiday is midsummer."}]
    mvp_ingestion.ingest_messages(explicit)
    mvp_ingestion.ingest_messages(auto_saved)

    explicit_facts = mvp_ingestion.fact_search(save_intent="explicit_user_request")
    opencode_profile = mvp_ingestion.profile_get("user", save_intent_source="opencode")

    assert [fact["predicate"] for fact in explicit_facts["results"]] == ["owns_item"]
    assert opencode_profile["facts"][0]["predicate"] == "favorite_holiday"
    assert opencode_profile["facts"][0]["confidence"] == "medium"
    assert opencode_profile["facts"][0]["confidence_reason"] == (
        "Extracted from client auto-save memory, so confidence is reduced."
    )


def test_fact_search_query_filters_across_fact_text() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [{"role": "user", "text": "I own a silver field recorder."}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["messages"] = [{"role": "user", "text": "I own a teal macro lens."}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.fact_search(query="teal macro lens")

    assert [fact["object"] for fact in result["results"]] == ["a teal macro lens"]


def test_fact_search_batches_shared_source_conversation_hydration() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "My name is Taylor. I work as a backend engineer."}
    ]
    mvp_ingestion.ingest_messages(conversation)
    metadata.get_calls.clear()
    metadata.get_many_calls.clear()

    result = mvp_ingestion.fact_search(query="Taylor backend engineer")

    assert {fact["predicate"] for fact in result["results"]} >= {
        "profile_name",
        "profile_role",
    }
    assert metadata.get_calls == []
    assert metadata.get_many_calls == [[conversation["id"]]]


def test_fact_search_reuses_one_request_local_conversation_text_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "My name is Taylor. I work as a backend engineer."}
    ]
    mvp_ingestion.ingest_messages(conversation)
    observed_caches: list[dict[int, str] | None] = []
    original = mvp_ingestion._conversation_search_text_with_cache

    def tracking_search_text(
        source: dict[str, Any], *, cache: dict[int, str] | None
    ) -> str:
        observed_caches.append(cache)
        return original(source, cache=cache)

    monkeypatch.setattr(
        mvp_ingestion,
        "_conversation_search_text_with_cache",
        tracking_search_text,
    )

    result = mvp_ingestion.fact_search(query="Taylor backend engineer")

    assert len(result["results"]) > 1
    assert len(observed_caches) > 1
    assert observed_caches[0] is not None
    assert all(cache is observed_caches[0] for cache in observed_caches)
    assert len(observed_caches[0]) == 1


def test_fact_source_hydration_respects_backend_batch_bound() -> None:
    metadata, _ = _configure_stubs()
    facts = []
    for index in range(501):
        memory_id = f"00000000-0000-4000-8000-{index:012d}"
        metadata.by_id[memory_id] = {"id": memory_id, "messages": []}
        facts.append({"source_conversation_id": memory_id})

    hydrated = mvp_ingestion._source_conversations_for_facts(facts)

    assert len(hydrated) == 501
    assert [len(batch) for batch in metadata.get_many_calls] == [500, 1]
    assert metadata.get_calls == []


def test_fact_search_filters_scope_before_source_hydration() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "My name is Taylor."}]
    mvp_ingestion.ingest_messages(conversation)
    foreign_memory_id = "99999999-9999-4999-8999-999999999999"
    metadata.by_id[foreign_memory_id] = {
        "id": foreign_memory_id,
        "messages": [{"role": "user", "text": "My name is Foreign."}],
        "metadata": {"project_id": "foreign-project"},
    }
    metadata._facts.append(
        {
            "id": "foreign-fact",
            "subject": "user",
            "predicate": "profile_name",
            "object": "Foreign",
            "source_conversation_id": foreign_memory_id,
            "project_id": "foreign-project",
            "qualifiers": {},
        }
    )
    metadata.get_calls.clear()
    metadata.get_many_calls.clear()

    result = mvp_ingestion.fact_search(predicate="profile_name")

    assert [fact["object"] for fact in result["results"]] == ["Taylor"]
    assert metadata.get_many_calls == [[conversation["id"]]]
    assert foreign_memory_id not in metadata.get_many_calls[0]


def test_search_fuses_fact_candidates_without_vector_or_lexical_candidates() -> None:
    _, vectors = _configure_stubs(retrieval_keyword_enabled=False)
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "I own a teal macro lens."}]
    mvp_ingestion.ingest_messages(conversation)
    vectors.rows = []

    result = mvp_ingestion.search("teal macro lens", include_query_plan=True)

    assert result["results"][0]["id"] == conversation["id"]
    assert result["results"][0]["text"] == "I own a teal macro lens."
    assert result["diagnostics"]["ranking"]["source_candidate_counts"]["fact"] == 1


@pytest.mark.parametrize(
    ("source", "expected_keyword_limit", "expected_fact_limit"),
    [
        (None, 6, 6),
        ("manual", 50, 25),
    ],
)
def test_search_adapts_candidate_limits_without_narrowing_filtered_queries(
    monkeypatch: pytest.MonkeyPatch,
    source: str | None,
    expected_keyword_limit: int,
    expected_fact_limit: int,
) -> None:
    _configure_stubs()
    observed: dict[str, int] = {}

    def keyword_candidates(
        _metadata_store: Any,
        _query: str,
        *,
        limit: int,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        observed["keyword"] = limit
        return []

    def fact_candidates(
        _query: str,
        *,
        limit: int,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        observed["fact"] = limit
        return []

    monkeypatch.setattr(mvp_ingestion, "_keyword_conversations", keyword_candidates)
    monkeypatch.setattr(mvp_ingestion, "_fact_candidate_rows", fact_candidates)

    mvp_ingestion.search("candidate budget", top_k=2, source=source)

    assert observed == {
        "keyword": expected_keyword_limit,
        "fact": expected_fact_limit,
    }


def test_fact_search_query_requires_identifier_match() -> None:
    _configure_stubs()
    marker = "QA_MARKER_SCOPELESS"
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [
        {"role": "user", "text": f"{marker} hardware adapter is beta dock."}
    ]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["messages"] = [
        {"role": "user", "text": "QA_OTHER_SCOPELESS hardware adapter is carbon sled."}
    ]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.fact_search(query=f"{marker} hardware adapter")

    assert [fact["object"] for fact in result["results"]] == ["beta dock"]


def test_ask_ignores_unrelated_recent_facts_for_identifier_question() -> None:
    _configure_stubs()
    marker = "QA_MARKER_SCOPELESS_ASK"
    older = _valid_conversation()
    older["id"] = "11111111-1111-4111-8111-111111111111"
    older["timestamp"] = "2026-01-01T00:00:00Z"
    older["messages"] = [
        {"role": "user", "text": f"{marker} hardware adapter is alpha dock."}
    ]
    newer = _valid_conversation()
    newer["id"] = "22222222-2222-4222-8222-222222222222"
    newer["timestamp"] = "2026-02-01T00:00:00Z"
    newer["messages"] = [
        {"role": "user", "text": f"{marker} hardware adapter changes to beta dock."}
    ]
    distractor = _valid_conversation()
    distractor["id"] = "33333333-3333-4333-8333-333333333333"
    distractor["timestamp"] = "2026-03-01T00:00:00Z"
    distractor["messages"] = [
        {"role": "user", "text": "QA_OTHER_SCOPELESS_ASK hardware adapter is carbon sled."}
    ]
    mvp_ingestion.ingest_messages(older)
    mvp_ingestion.ingest_messages(newer)
    mvp_ingestion.ingest_messages(distractor)

    result = mvp_ingestion.ask(f"Which hardware adapter should {marker} use?", top_k=5)

    assert result["answer_basis"] == "fact_layer"
    assert result["answer"] == "beta dock"
    assert result["latest"]["value"] == "beta dock"
    assert {fact["subject"] for fact in result["facts"]} == {
        f"{marker} hardware adapter"
    }


def test_conflicting_active_facts_return_conflict_basis() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [{"role": "user", "text": "I own a red compact camera."}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["messages"] = [{"role": "user", "text": "I own a black Fender camera."}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.ask("What camera do I own?", top_k=5)

    assert result["answer_basis"] == "conflict"
    assert result["confidence"] == "low"
    assert result["confidence_reason"] == (
        "Multiple latest facts match the question at the same timestamp but disagree."
    )
    assert "red compact camera" in result["answer"]
    assert "black Fender" in result["answer"]


def test_assistant_fact_is_corroborated_by_direct_user_memory() -> None:
    _configure_stubs()
    assistant = _valid_conversation()
    assistant["id"] = "11111111-1111-4111-8111-111111111111"
    assistant["messages"] = [{"role": "assistant", "text": "The creator is Ada Lovelace."}]
    user = _valid_conversation()
    user["id"] = "22222222-2222-4222-8222-222222222222"
    user["timestamp"] = "2026-01-02T00:00:00Z"
    user["messages"] = [
        {"role": "user", "text": "I checked the credits: Ada Lovelace created this project."}
    ]
    mvp_ingestion.ingest_messages(assistant)
    mvp_ingestion.ingest_messages(user)

    result = mvp_ingestion.ask("Who is the creator?", top_k=5, max_context_tokens=50)

    assert result["answer_basis"] == "mixed"
    assert result["confidence_reason"] == (
        "Weak normalized facts were corroborated by direct user conversation evidence."
    )
    assert result["facts"][0]["source_quality"] == "assistant_statement"
    assert any(row["role"] == "user" for row in result["results"])
    assert result["structured_evidence"]["facts"]
    assert result["structured_evidence"]["results"]
    assert {item["type"] for item in result["evidence"]} == {"fact", "chunk"}
    assert result["chunks_selected"] >= 1
    assert result["context_tokens_used"] <= 50


def test_direct_user_memory_conflicting_with_assistant_fact_returns_both_sides() -> None:
    _configure_stubs()
    assistant = _valid_conversation()
    assistant["id"] = "11111111-1111-4111-8111-111111111111"
    assistant["messages"] = [{"role": "assistant", "text": "The creator is Ada Lovelace."}]
    user = _valid_conversation()
    user["id"] = "22222222-2222-4222-8222-222222222222"
    user["timestamp"] = "2026-01-02T00:00:00Z"
    user["messages"] = [
        {"role": "user", "text": "I checked the credits: Grace Hopper created this project."}
    ]
    mvp_ingestion.ingest_messages(assistant)
    mvp_ingestion.ingest_messages(user)

    result = mvp_ingestion.ask("Who is the creator?", top_k=5)

    assert result["answer_basis"] == "conflict"
    assert result["confidence"] == "low"
    assert "Ada Lovelace" in result["answer"]
    assert "Grace Hopper" in result["answer"]
    assert result["structured_evidence"]["facts"]
    assert any(row["role"] == "user" for row in result["structured_evidence"]["results"])
    assert {
        item["conversation_id"] for item in result["provenance"]
    } == {assistant["id"], user["id"]}


def test_high_confidence_direct_fact_keeps_fast_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "The creator is Ada Lovelace."}]
    mvp_ingestion.ingest_messages(conversation)
    monkeypatch.setattr(
        mvp_ingestion,
        "_search_for_ask",
        lambda **_kwargs: pytest.fail("authoritative fact should use the fast path"),
    )

    result = mvp_ingestion.ask("Who is the creator?", top_k=5)

    assert result["answer_basis"] == "fact_layer"
    assert result["answer"] == "Ada Lovelace"
    assert result["results"] == []


def test_ask_returns_latest_fact_by_memory_timestamp() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["source"] = "codex"
    first["timestamp"] = "2026-08-12T00:00:00Z"
    first["messages"] = [{"role": "user", "text": "The command name is alpha runner."}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["source"] = "hermes"
    second["timestamp"] = "2026-12-12T00:00:00Z"
    second["messages"] = [{"role": "user", "text": "The command name is beta runner."}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.ask("What is the command name?", top_k=5)

    assert result["answer_basis"] == "fact_layer"
    assert result["answer"] == "beta runner"
    assert result["latest"] == {
        "value": "beta runner",
        "stored_at": "2026-12-12T00:00:00Z",
        "author": "hermes",
        "fact_id": result["facts"][0]["id"],
        "subject": "project",
        "predicate": "command_name",
        "source_conversation_id": "22222222-2222-4222-8222-222222222222",
    }
    assert [entry["value"] for entry in result["fact_timeline"]] == [
        "beta runner",
        "alpha runner",
    ]
    assert result["facts"][0]["stored_at"] == "2026-12-12T00:00:00Z"
    assert result["facts"][0]["author"] == "hermes"
    assert result["evidence"][1]["used_in_answer"] is False


def test_ask_reports_conflict_for_latest_same_timestamp_values() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["source"] = "codex"
    first["timestamp"] = "2026-08-12T00:00:00Z"
    first["messages"] = [{"role": "user", "text": "The indexing strategy is lexical windows."}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["source"] = "hermes"
    second["timestamp"] = "2026-08-12T00:00:00Z"
    second["messages"] = [{"role": "user", "text": "The indexing strategy is semantic chunks."}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.ask("What is the indexing strategy?", top_k=5)

    assert result["answer_basis"] == "conflict"
    assert result["confidence"] == "low"
    assert set(result["latest"]["values"]) == {"semantic chunks", "lexical windows"}
    assert result["latest"]["stored_at"] == "2026-08-12T00:00:00Z"
    assert "semantic chunks" in result["answer"]
    assert "lexical windows" in result["answer"]


def test_fact_answer_uses_specific_question_tokens() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [{"role": "user", "text": "I like QA red beacon potato chips."}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["messages"] = [{"role": "user", "text": "I like QA blue beacon corn chips."}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    result = mvp_ingestion.ask("What QA snack do I like with blue beacon?", top_k=5)

    assert result["answer_basis"] == "fact_layer"
    assert result["answer"] == "QA blue beacon corn chips"
    assert [fact["object"] for fact in result["facts"]] == ["QA blue beacon corn chips"]


def test_fact_answer_can_include_retrieval_context_as_mixed() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "I own a compact camera with zoom lens, cherry."},
        {"role": "assistant", "text": "We discussed using that camera for studio tracking."},
    ]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("What camera do I own and what context/source discussed it?", top_k=2)

    assert result["answer_basis"] == "mixed"
    assert "compact camera" in result["answer"]
    assert "Context from memory" in result["answer"]
    assert result["results"]


def test_corrected_fact_outranks_stale_chunk_during_context_arbitration() -> None:
    _configure_stubs()
    old = _valid_conversation()
    old["id"] = "11111111-1111-4111-8111-111111111111"
    old["messages"] = [{"role": "user", "text": "I own a compact camera with zoom lens, cherry."}]
    correction = _valid_conversation()
    correction["id"] = "22222222-2222-4222-8222-222222222222"
    correction["timestamp"] = "2026-01-02T00:00:00Z"
    correction["messages"] = [
        {"role": "user", "text": "Actually, my compact camera is TV yellow, not cherry."}
    ]
    mvp_ingestion.ingest_messages(old)
    mvp_ingestion.ingest_messages(correction)

    result = mvp_ingestion.ask(
        "What camera do I own and what context/source discussed it?",
        top_k=5,
    )

    assert result["answer_basis"] == "mixed"
    assert result["facts"][0]["object_normalized"] == "compact camera is TV yellow"
    assert result["facts"][0]["source_quality"] == "corrected_by_user"
    assert not result["answer"].startswith("Evidence disagrees:")
    assert result["structured_evidence"]["results"]


def test_profile_and_recurring_topic_facts_are_extracted() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "My name is Tyran. I work as a backend engineer."},
        {"role": "assistant", "text": "We discussed FastAPI, MCP, SQLite, and pytest."},
    ]
    mvp_ingestion.ingest_messages(conversation)

    profile = mvp_ingestion.profile_get("user")
    predicates = {fact["predicate"] for fact in profile["facts"]}
    topic_fact = next(fact for fact in profile["facts"] if fact["predicate"] == "recurring_topic")

    assert "profile_name" in predicates
    assert "profile_role" in predicates
    assert "recurring_topic" in predicates
    assert topic_fact["source_quality"] == "inferred_from_conversation"
    assert topic_fact["confidence_reason"] == "Inferred from recurring conversation topics."
    assert profile["summary"]["basis"] == "active_facts"
    assert "profile_name: Tyran" in profile["summary"]["text"]
    assert profile["summary"]["active_fact_count"] <= len(profile["facts"])
    assert profile["summary"]["source_quality_counts"]["direct_user_statement"] == 2
    assert "inferred_from_conversation" not in profile["summary"]["source_quality_counts"]
    assert all(
        fact["source_quality"] in {"direct_user_statement", "corrected_by_user"}
        for fact in profile["profile_facts"]
    )
    stored = getattr(mvp_ingestion._runtime().metadata_store, "_generated_summaries")
    assert stored[profile["summary"]["id"]]["type"] == "profile"
    assert stored[profile["summary"]["id"]]["provenance_status"] == "fact_ids"


def test_profile_summary_text_deduplicates_repeated_topic_lines() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["messages"] = [
        {"role": "assistant", "text": "We discussed FastAPI, MCP, SQLite, and pytest."}
    ]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["messages"] = [
        {"role": "assistant", "text": "Again we discussed FastAPI, MCP, SQLite, and pytest."}
    ]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    profile = mvp_ingestion.profile_get("user", predicate="recurring_topic")
    summary_text = profile["summary"]["text"]

    assert len(profile["facts"]) == 8
    for topic in ("backend", "mcp", "sql", "testing"):
        assert summary_text.count(f"recurring_topic: {topic}") == 1
    assert "more active fact" not in summary_text


def test_default_profile_projection_omits_assistant_and_inferred_facts() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "My name is Taylor."},
        {"role": "assistant", "text": "Taylor prefers quiet notification settings."},
    ]
    conversation["metadata"]["topics"] = ["memory", "memory", "retrieval"]

    mvp_ingestion.ingest_messages(conversation)

    profile = mvp_ingestion.profile_get("user")

    assert [fact["predicate"] for fact in profile["profile_facts"]] == ["profile_name"]
    assert "recurring_topic" not in profile["summary"]["text"]


def test_profile_summary_preserves_distinct_unsuperseded_values() -> None:
    _configure_stubs()
    first = _valid_conversation()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["timestamp"] = "2026-01-01T00:00:00Z"
    first["messages"] = [{"role": "user", "text": "My favorite food is old curry."}]
    second = _valid_conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["timestamp"] = "2026-01-02T00:00:00Z"
    second["messages"] = [{"role": "user", "text": "My favorite food is new ramen."}]
    mvp_ingestion.ingest_messages(first)
    mvp_ingestion.ingest_messages(second)

    profile = mvp_ingestion.profile_get("user", predicate="favorite_food")

    assert len(profile["facts"]) == 2
    assert profile["summary"]["active_fact_count"] == 2
    assert profile["summary"]["text"] == (
        "favorite_food: new ramen; favorite_food: old curry"
    )


def test_profile_summary_handles_empty_filtered_view() -> None:
    _configure_stubs()

    profile = mvp_ingestion.profile_get("user", predicate="profile_name")

    assert profile["facts"] == []
    assert profile["summary"]["text"] == "No active profile facts match the requested filters."
    assert profile["summary"]["active_fact_count"] == 0
    assert profile["summary"]["filters"] == {"predicate": "profile_name", "status": "active"}


def test_project_fact_questions_match_named_subjects() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["title"] = "Velvet Lantern"
    conversation["messages"] = [
        {"role": "user", "text": "Velvet Lantern creator is Ada."}
    ]
    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.ask("Who created Velvet Lantern?", top_k=5)

    assert result["answer_basis"] == "fact_layer"
    assert result["answer"] == "Ada"


def test_external_fact_extractor_hook_adds_normalized_facts() -> None:
    metadata, vectors = _configure_stubs()
    runtime = mvp_ingestion._runtime()
    runtime.fact_extractor = lambda conversation, messages: [
        {
            "subject": "user",
            "predicate": "profile_identity",
            "object": "a tester",
            "source_message_indexes": [0],
            "evidence_span": {"message_index": 0, "start": 0, "end": 22},
            "extractor_name": "test-extractor",
            "extractor_version": "1.0",
            "rule_identifier": "identity-v1",
        }
    ]
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "I identify as a tester."}]

    mvp_ingestion.ingest_messages(conversation)

    assert metadata._facts[0]["object"] == "a tester"
    public = mvp_ingestion.fact_search(predicate="profile_identity")["results"][0]
    assert public["extractor_name"] == "test-extractor"
    assert public["extractor_version"] == "1.0"
    assert public["rule_identifier"] == "identity-v1"
    assert public["validation_status"] == "validated"


def test_fact_validation_metadata_is_deterministic() -> None:
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "My favorite color is teal."}]

    first = mvp_ingestion.extract_facts(conversation)[0]
    second = mvp_ingestion.extract_facts(conversation)[0]

    stable_fields = ("id", "subject", "predicate", "object", "confidence", "confidence_reason")
    assert {field: first[field] for field in stable_fields} == {
        field: second[field] for field in stable_fields
    }
    assert first["qualifiers"]["extraction"] == second["qualifiers"]["extraction"]


@pytest.mark.parametrize(
    "text",
    [
        "I am not a tester.",
        "If I own a cobalt camera, remind me to insure it.",
    ],
)
def test_negated_and_hypothetical_candidates_are_not_stored(text: str) -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": text}]

    mvp_ingestion.ingest_messages(conversation)

    assert getattr(metadata, "_facts", []) == []


@pytest.mark.parametrize(
    ("text", "assertion_type", "confidence", "score", "temporal_scope"),
    [
        (
            "My favorite color is teal.",
            "asserted",
            "high",
            0.9,
            "ongoing",
        ),
        (
            'Someone said "I own a cobalt camera."',
            "quoted",
            "low",
            0.3,
            "ongoing",
        ),
        (
            "I think My favorite color is teal.",
            "uncertain",
            "low",
            0.4,
            "ongoing",
        ),
        (
            "For now, My favorite editor is Vim.",
            "temporary",
            "medium",
            0.6,
            "temporary",
        ),
    ],
)
def test_assertion_context_calibrates_fact_confidence(
    text: str,
    assertion_type: str,
    confidence: str,
    score: float,
    temporal_scope: str,
) -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": text}]

    mvp_ingestion.ingest_messages(conversation)

    fact = mvp_ingestion.fact_search()["results"][0]
    assert fact["assertion_type"] == assertion_type
    assert fact["confidence"] == confidence
    assert fact["confidence_score"] == score
    assert fact["temporal_scope"] == temporal_scope
    assert fact["validation_status"] == "validated"
    assert fact["extractor_name"] == "deterministic_rules"
    assert fact["extractor_version"] == "1"
    assert fact["rule_identifier"].startswith("rule:")
    assert fact["source_role"] == "user"
    assert fact["evidence_span"]["message_index"] == 0
    assert text[fact["evidence_span"]["start"] : fact["evidence_span"]["end"]]


@pytest.mark.parametrize(
    "raw_fact",
    [
        {
            "subject": "user",
            "predicate": "profile_identity",
            "object": "a tester",
            "source_message_indexes": [0],
            "extractor_name": "test-extractor",
            "extractor_version": "1.0",
            "rule_identifier": "identity-v1",
        },
        {
            "subject": "user",
            "predicate": "profile_identity",
            "object": "a tester",
            "source_message_indexes": [0, 99],
            "evidence_span": {"message_index": 0, "start": 0, "end": 22},
            "extractor_name": "test-extractor",
            "extractor_version": "1.0",
            "rule_identifier": "identity-v1",
        },
        {
            "subject": "user",
            "predicate": "profile_identity",
            "object": "unsupported claim",
            "source_message_indexes": [0],
            "evidence_span": {"message_index": 0, "start": 0, "end": 22},
            "extractor_name": "test-extractor",
            "extractor_version": "1.0",
            "rule_identifier": "identity-v1",
        },
    ],
)
def test_external_fact_extractor_rejects_malformed_or_unsupported_output(
    raw_fact: dict[str, Any],
) -> None:
    metadata, _ = _configure_stubs()
    mvp_ingestion._runtime().fact_extractor = lambda **_kwargs: [raw_fact]
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "I identify as a tester."}]

    mvp_ingestion.ingest_messages(conversation)

    assert getattr(metadata, "_facts", []) == []


def test_legacy_fact_is_exposed_without_inventing_evidence() -> None:
    public = mvp_ingestion._public_fact(
        {
            "id": "fact-legacy",
            "subject": "user",
            "predicate": "profile_name",
            "object": "Taylor",
            "qualifiers": {},
        }
    )

    assert public["validation_status"] == "legacy"
    assert "evidence_span" not in public
    assert "confidence_score" not in public


def test_graph_extraction_is_opt_in_for_ingestion() -> None:
    metadata, _ = _configure_stubs(graph_enabled=False)
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "Velvet Lantern uses PGVector."}]

    result = mvp_ingestion.ingest_messages(conversation)

    assert "graph" not in result
    assert not hasattr(metadata, "_graph_relationships")


def test_graph_records_are_stored_when_enabled() -> None:
    metadata, _ = _configure_stubs(graph_enabled=True)
    conversation = _valid_conversation()
    conversation["title"] = "Velvet Lantern"
    conversation["messages"] = [
        {"role": "user", "text": "Velvet Lantern uses PGVector. The creator is Ada Lovelace."}
    ]

    result = mvp_ingestion.ingest_messages(conversation)
    entities = mvp_ingestion.graph_entity_search()["results"]
    relationships = mvp_ingestion.graph_relationship_search()["results"]

    assert result["graph"]["entities"] >= 3
    assert {entity["normalized_name"] for entity in entities} >= {"velvet lantern", "pgvector"}
    assert {relationship["predicate"] for relationship in relationships} >= {"uses_tool", "created_by"}
    assert all(relationship["provenance"] for relationship in relationships)
    assert metadata._graph_entities


def test_conflicting_graph_relationships_are_superseded() -> None:
    _configure_stubs(graph_enabled=True, allow_trusted_appends=True)
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "Velvet Lantern changed to blue."}]
    mvp_ingestion.ingest_messages(conversation)

    updated = _valid_conversation()
    updated["messages"] = [
        {"role": "user", "text": "Velvet Lantern changed to blue."},
        {"role": "user", "text": "Velvet Lantern changed to green."},
    ]
    mvp_ingestion.ingest_messages(updated)

    relationships = mvp_ingestion.graph_relationship_search(include_superseded=True)["results"]
    changed = [row for row in relationships if row["predicate"] == "changed_to"]

    assert {row["object"] for row in changed} == {"blue", "green"}
    assert any(row["superseded_by"] for row in changed if row["object"] == "blue")


def test_trusted_append_extracts_graph_only_from_new_messages(monkeypatch) -> None:
    original_extract = mvp_ingestion.extract_memory_graph
    calls: list[tuple[int, int]] = []

    def recording_extract(
        conversation: dict[str, Any],
        *,
        messages: list[dict[str, Any]] | None = None,
        start_message_index: int = 0,
    ) -> dict[str, list[dict[str, Any]]]:
        selected = conversation.get("messages", []) if messages is None else messages
        calls.append((len(selected), start_message_index))
        return original_extract(
            conversation,
            messages=messages,
            start_message_index=start_message_index,
        )

    monkeypatch.setattr(mvp_ingestion, "extract_memory_graph", recording_extract)
    _configure_stubs(graph_enabled=True, allow_trusted_appends=True)
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "Velvet Lantern uses PGVector."},
        {"role": "assistant", "text": "Recorded."},
    ]
    mvp_ingestion.ingest_messages(conversation)

    updated = _valid_conversation()
    updated["messages"] = [
        *conversation["messages"],
        {"role": "user", "text": "Velvet Lantern changed to green."},
    ]
    result = mvp_ingestion.ingest_messages(updated)

    assert calls == [(2, 0), (1, 2)]
    assert result["appended_messages"] == 1
    relationships = mvp_ingestion.graph_relationship_search(include_superseded=True)["results"]
    appended = next(row for row in relationships if row["predicate"] == "changed_to")
    assert appended["provenance"][0]["message_index"] == 2


def test_ingest_messages_enriches_topics() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [
        {"role": "user", "text": "Build FastAPI endpoint with MCP and SQLite search"},
        {"role": "assistant", "text": "Use pytest for tests and add docker setup"},
    ]

    mvp_ingestion.ingest_messages(conversation)
    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    topics = stored["metadata"].get("topics", [])

    assert "mcp" in topics
    assert "backend" in topics
    assert "sql" in topics
    assert "testing" in topics
    assert "docker" in topics


def test_ingest_messages_records_stage_metrics_and_spans(monkeypatch) -> None:
    spans: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    class FakeSpan:
        def __init__(self, record: tuple[str, dict[str, Any], dict[str, Any]]) -> None:
            self._record = record

        def set_attribute(self, key: str, value: Any) -> None:
            self._record[2][key] = value

    class FakeSpanContext:
        def __init__(self, name: str, attributes: dict[str, Any] | None = None) -> None:
            self._record = (name, dict(attributes or {}), {})

        def __enter__(self) -> FakeSpan:
            spans.append(self._record)
            return FakeSpan(self._record)

        def __exit__(self, *_args: Any) -> None:
            return None

    def fake_span(name: str, *, attributes: dict[str, Any] | None = None) -> FakeSpanContext:
        return FakeSpanContext(name, attributes)

    monkeypatch.setattr(mvp_ingestion, "start_observability_span", fake_span)
    metrics.reset()
    _configure_stubs()

    conversation = _valid_conversation()
    conversation["title"] = "Velvet Lantern"
    conversation["messages"] = [
        {"role": "user", "text": "Velvet Lantern creator is Ada."}
    ]

    mvp_ingestion.ingest_messages(conversation)
    snapshot = metrics.snapshot()

    assert {
        "ingestion.normalize",
        "ingestion.validate_schema",
        "ingestion.dedupe_lookup",
        "ingestion.metadata_insert",
        "ingestion.chunk",
        "ingestion.embedding",
        "ingestion.vector_insert",
        "ingestion.fact_extract",
    }.issubset({name for name, _attributes, _set_attributes in spans})
    for stage in (
        "normalize",
        "validate_schema",
        "dedupe_lookup",
        "metadata_insert",
        "chunk",
        "embedding",
        "vector_insert",
        "fact_extract",
    ):
        assert (
            f"memory_ingestion_stage_duration_ms{{stage={stage}}}"
            in snapshot["histograms"]
        )
    assert "Velvet Lantern creator is Ada" not in str(spans)
    assert all("memory.duration_ms" in set_attributes for _, _, set_attributes in spans)


def test_ingest_messages_preserves_existing_topics() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["metadata"]["topics"] = ["custom-topic", "mcp"]
    conversation["messages"] = [
        {"role": "user", "text": "MCP API design"},
    ]

    mvp_ingestion.ingest_messages(conversation)
    stored = metadata.by_id["d9fd4c95-9cb3-4fd5-b967-3027f8863210"]
    topics = stored["metadata"]["topics"]

    assert topics[0] == "custom-topic"
    assert topics.count("mcp") == 1


def test_ingest_accepts_top_level_thread_id_as_metadata_alias() -> None:
    metadata, _ = _configure_stubs()
    conversation = _valid_conversation()
    conversation["thread_id"] = "thread-top-level"

    mvp_ingestion.ingest_messages(conversation)

    stored = metadata.by_id[conversation["id"]]
    assert stored["metadata"]["thread_id"] == "thread-top-level"


def test_profile_name_extraction_removes_trailing_save_command() -> None:
    _configure_stubs()
    conversation = _valid_conversation()
    conversation["messages"] = [{"role": "user", "text": "My name is Artemy, save it."}]

    mvp_ingestion.ingest_messages(conversation)

    result = mvp_ingestion.fact_search(subject="user", predicate="profile_name")
    assert [fact["object"] for fact in result["results"]] == ["Artemy"]


def test_schema_file_from_config_is_used(tmp_path: Path) -> None:
    schema_path = tmp_path / "conversation.custom.schema.json"
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "source": {"type": "string"},
            "timestamp": {"type": "string"},
            "messages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {"type": "string"},
                        "text": {"type": "string"},
                        "hash": {"type": "string"},
                    },
                    "required": ["role", "text", "hash"],
                },
            },
            "metadata": {
                "type": "object",
                "required": ["imported_at", "updated_at", "conversation_hash"],
            },
            "must_exist": {"type": "string"},
        },
        "required": ["id", "source", "timestamp", "messages", "metadata", "must_exist"],
        "additionalProperties": True,
    }
    schema_path.write_text(json.dumps(schema), encoding="utf-8")

    mvp_ingestion.configure_runtime(
        config={
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
            "paths": {"data_dir": str(tmp_path / "data")},
            "schema": {"file": str(schema_path)},
        }
    )

    with pytest.raises(jsonschema.ValidationError):
        mvp_ingestion.validate_json(_valid_conversation())


def test_custom_schema_runtime_does_not_leak_to_default_runtime(tmp_path: Path) -> None:
    schema_path = tmp_path / "conversation.custom.schema.json"
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "source": {"type": "string"},
            "timestamp": {"type": "string"},
            "messages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {"type": "string"},
                        "text": {"type": "string"},
                        "hash": {"type": "string"},
                    },
                    "required": ["role", "text", "hash"],
                },
            },
            "metadata": {
                "type": "object",
                "required": ["imported_at", "updated_at", "conversation_hash"],
            },
            "must_exist": {"type": "string"},
        },
        "required": ["id", "source", "timestamp", "messages", "metadata", "must_exist"],
        "additionalProperties": True,
    }
    schema_path.write_text(json.dumps(schema), encoding="utf-8")

    mvp_ingestion.configure_runtime(
        config={
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
            "paths": {"data_dir": str(tmp_path / "custom-data")},
            "schema": {"file": str(schema_path)},
        }
    )
    with pytest.raises(jsonschema.ValidationError):
        mvp_ingestion.validate_json(_valid_conversation())

    _configure_stubs()

    mvp_ingestion.validate_json(mvp_ingestion.normalize_conversation_json(_valid_conversation()))


@pytest.mark.asyncio
async def test_mvp_agents_keep_independent_schema_runtimes(tmp_path: Path) -> None:
    schema_path = tmp_path / "conversation.custom.schema.json"
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "source": {"type": "string"},
            "timestamp": {"type": "string"},
            "messages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {"type": "string"},
                        "text": {"type": "string"},
                        "hash": {"type": "string"},
                    },
                    "required": ["role", "text", "hash"],
                },
            },
            "metadata": {
                "type": "object",
                "required": ["imported_at", "updated_at", "conversation_hash"],
            },
            "must_exist": {"type": "string"},
        },
        "required": ["id", "source", "timestamp", "messages", "metadata", "must_exist"],
        "additionalProperties": True,
    }
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    custom_agent = MVPIngestionAgent(
        config={
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
            "paths": {"data_dir": str(tmp_path / "custom-data")},
            "schema": {"file": str(schema_path)},
        }
    )
    default_agent = MVPIngestionAgent(
        config={
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
            "paths": {"data_dir": str(tmp_path / "default-data")},
        }
    )

    with pytest.raises(jsonschema.ValidationError):
        await custom_agent.ingest_messages(_valid_conversation())
    result = await default_agent.ingest_messages(_valid_conversation())

    assert result["status"] == "ok"


def test_schema_missing_code_required_fields_fails_startup(tmp_path: Path) -> None:
    schema_path = tmp_path / "conversation.incompatible.schema.json"
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "source": {"type": "string"},
        },
        "required": ["id", "source"],
        "additionalProperties": True,
    }
    schema_path.write_text(json.dumps(schema), encoding="utf-8")

    with pytest.raises(ValueError, match="incompatible with code expectations"):
        mvp_ingestion.build_runtime(
            {
                "providers": {"embeddings": "local", "vector_db": "in_memory"},
                "paths": {"data_dir": str(tmp_path / "data")},
                "schema": {"file": str(schema_path)},
            }
        )
