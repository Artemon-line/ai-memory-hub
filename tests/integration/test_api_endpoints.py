from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import sqlite3
import time
from pathlib import Path

import jsonschema
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey

from memory.api import external_oidc
from memory.api.server import create_app
from memory.auth import (
    AUTH_ERROR_CODE_HEADER,
    AUTH_MISSING_SCOPES_HEADER,
    AUTH_REQUIRED_SCOPES_HEADER,
)
from memory.backend.metadata_store import (
    PROJECT_ROLE_READER,
    PROJECT_ROLE_WRITER,
    SQLiteMetadataStore,
)
from memory.backend.vector_store import InMemoryVectorStore
from memory.config import ensure_token_hash_secret, parse_config
from memory.ingestion import mvp_ingestion
from memory.ingestion.mvp_ingestion_agent import MVPIngestionAgent
from memory.observability.metrics import metrics

_IMPORT_FIXTURES = Path(__file__).parents[1] / "fixtures" / "importers"


class StubEmbedder(mvp_ingestion.EmbeddingProvider):
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(text))] for text in texts]
    dimension: int = 32



class StubMetadataStore:
    def __init__(self):
        self.rows: dict[str, dict[str, object]] = {}
        self.auth_tokens: dict[str, str] = {}

    def insert(self, conversation_json: dict[str, object]) -> str:
        memory_id = str(conversation_json["id"])
        self.rows[memory_id] = conversation_json
        return memory_id

    def is_fully_indexed(self, conversation_id: str) -> bool:
        return conversation_id in self.rows

    def get(self, memory_id: str):
        return self.rows.get(memory_id)

    def get_many(self, ids: list[str]):
        return {id_: self.rows[id_] for id_ in ids if id_ in self.rows}


class StubVectorStore:
    def __init__(self):
        self.rows: list[dict[str, object]] = []

    def insert(self, metadata_id: str, embeddings: list[dict[str, object]], replace: bool = False) -> None:
        if replace:
            self.rows = [row for row in self.rows if row["memory_id"] != metadata_id]
        for item in embeddings:
            self.rows.append({"memory_id": metadata_id, **item})

    def search(self, query_vector: list[float], top_k: int = 5):
        _ = query_vector
        return [
            {
                "memory_id": row["memory_id"],
                "chunk_index": row["chunk_index"],
                "role": row["role"],
                "text": row["text"],
                "score": float(index),
            }
            for index, row in enumerate(self.rows[:top_k])
        ]


def _runtime() -> mvp_ingestion.RuntimeDependencies:
    return mvp_ingestion.RuntimeDependencies(
        embedding_provider=StubEmbedder(),
        metadata_store=StubMetadataStore(),
        vector_store=StubVectorStore(),
        health_state={
            "mode": "ok",
            "metadata_provider": "sqlite",
            "vector_provider": "memory",
            "vector_fallback_active": False,
            "embedding": {
                "provider": "local",
                "model": "local-deterministic-hash",
                "dimension": 32,
            },
            "embedding_health": {
                "provider": "local",
                "model": "local-deterministic-hash",
                "dimension": 32,
                "status": "ok",
                "live_probe": False,
                "mode": "configuration",
            },
        },
    )


def _conversation() -> dict[str, object]:
    return {
        "id": "d9fd4c95-9cb3-4fd5-b967-3027f8863210",
        "source": "chatgpt",
        "timestamp": "2026-01-01T00:00:00Z",
        "messages": [{"role": "user", "text": "hello"}],
        "metadata": {"imported_at": "2026-01-01T00:00:00Z"},
    }


def _client() -> TestClient:
    runtime = _runtime()
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config={"providers": {"embeddings": "local", "vector_db": "in_memory"}},
        ingestion_agent=agent,
    )
    return TestClient(app)


def _import_client(
    *, insert_policy: str = "permissive"
) -> tuple[TestClient, StubMetadataStore, MVPIngestionAgent]:
    runtime = _runtime()
    store = runtime.metadata_store
    config = {
        "memory": {"insert_policy": insert_policy},
        "providers": {"embeddings": "local", "vector_db": "in_memory"},
    }
    agent = MVPIngestionAgent(
        config={**config, "interfaces": {"api": "true"}}, runtime=runtime
    )
    app = create_app(config=config, ingestion_agent=agent)
    return TestClient(app), store, agent


def _auth_client() -> tuple[TestClient, StubMetadataStore]:
    runtime = _runtime()
    store = runtime.metadata_store
    store.auth_tokens = {"token-a": "owner-a", "token-b": "owner-b"}
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config={
            "api": {"auth": "bearer_token"},
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        },
        ingestion_agent=agent,
    )
    return TestClient(app), store


def _oauth_client() -> TestClient:
    runtime = _runtime()
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config={
            "api": {
                "auth": "oauth_resource_server",
                "public_base_url": "https://memory.example.com",
                "oauth": {
                    "authorization_servers": ["https://auth.example.com"],
                    "issuer": "https://auth.example.com",
                    "jwt_secret": "test-secret",
                },
            },
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        },
        ingestion_agent=agent,
    )
    return TestClient(app)


def _external_oidc_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    allowed_domains: list[str] | None = None,
) -> tuple[TestClient, RSAKey, SQLiteMetadataStore]:
    key = RSAKey.generate_key(2048, parameters={"kid": "key-a", "alg": "RS256"})

    async def fetch(url: str) -> dict[str, object]:
        if url.endswith("openid-configuration"):
            return {
                "issuer": "https://keycloak.example.test/realms/home",
                "jwks_uri": "https://keycloak.example.test/realms/home/certs",
            }
        return {"keys": [key.as_dict(private=False)]}

    monkeypatch.setattr(external_oidc, "_fetch_json", fetch)
    runtime = _runtime()
    store = SQLiteMetadataStore(tmp_path / "metadata.sqlite3")
    runtime.metadata_store = store
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config={
            "api": {
                "auth": "oidc_resource_server",
                "public_base_url": "https://memory.example.com",
                "oidc": {
                    "issuer": "https://keycloak.example.test/realms/home",
                    "client_id": "ai-memory-hub",
                    "allowed_domains": allowed_domains or [],
                    "allowed_roles": ["memory-user"],
                    "role_scopes": {"memory-writer": ["memory:write"]},
                },
            },
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        },
        ingestion_agent=agent,
    )
    return TestClient(app), key, store


def _external_oidc_token(
    key: RSAKey,
    *,
    omit_claims: tuple[str, ...] = (),
    **claims: object,
) -> str:
    now = int(time.time())
    payload: dict[str, object] = {
        "iss": "https://keycloak.example.test/realms/home",
        "aud": "ai-memory-hub",
        "sub": "keycloak-user-a",
        "preferred_username": "alice",
        "name": "Alice Example",
        "email": "Alice@Example.Test",
        "email_verified": True,
        "scope": "memory:read",
        "realm_access": {"roles": ["memory-user"]},
        "iat": now,
        "exp": now + 300,
        **claims,
    }
    for claim in omit_claims:
        payload.pop(claim, None)
    return jwt.encode({"alg": "RS256", "kid": "key-a"}, payload, key)


def _sqlite_oauth_client(tmp_path) -> tuple[TestClient, SQLiteMetadataStore]:
    config = parse_config(
        {
            "api": {
                "auth": "oauth_resource_server",
                "public_base_url": "https://memory.example.com",
                "oauth": {
                    "authorization_servers": ["https://memory.example.com"],
                    "jwt_secret": "test-secret",
                },
            },
            "paths": {"data_dir": str(tmp_path / "data")},
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        }
    )
    ensure_token_hash_secret(config)
    store = SQLiteMetadataStore(tmp_path / "metadata.sqlite3")
    runtime = mvp_ingestion.RuntimeDependencies(
        embedding_provider=StubEmbedder(),
        metadata_store=store,
        vector_store=InMemoryVectorStore(dimension=1),
        health_state={"mode": "ok", "vector_fallback_active": False},
    )
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(config=config, ingestion_agent=agent)
    return TestClient(app), store


def _oauth_token(**claims: object) -> str:
    now = int(time.time())
    payload = {
        "sub": "owner-a",
        "iss": "https://auth.example.com",
        "aud": "https://memory.example.com/mcp",
        "exp": now + 300,
        "scope": "memory:read memory:write",
        **claims,
    }
    return _sign_hs256(payload, "test-secret")


def _hub_oauth_token(**claims: object) -> str:
    return _oauth_token(iss="https://memory.example.com", **claims)


def _sign_hs256(payload: dict[str, object], secret: str) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    header_part = _base64url_json(header)
    payload_part = _base64url_json(payload)
    signing_input = f"{header_part}.{payload_part}".encode("ascii")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_part}.{payload_part}.{_base64url(signature)}"


def _mcp_result_payload(response_text: str) -> dict[str, object]:
    for line in response_text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = json.loads(line.removeprefix("data: "))
        if "result" not in payload:
            continue
        content = payload["result"]["content"]
        assert isinstance(content, list) and content
        text = content[0]["text"]
        assert isinstance(text, str)
        return json.loads(text)
    raise AssertionError(f"No MCP result payload found in response: {response_text}")


def _mcp_event_result(response_text: str) -> dict[str, object]:
    for line in response_text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = json.loads(line.removeprefix("data: "))
        if "result" in payload:
            result = payload["result"]
            assert isinstance(result, dict)
            return result
    raise AssertionError(f"No MCP event result found in response: {response_text}")


def _base64url_json(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _base64url(raw)


def _base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sqlite_auth_client(tmp_path) -> tuple[TestClient, SQLiteMetadataStore]:
    config = parse_config(
        {
            "api": {"auth": "bearer_token"},
            "paths": {"data_dir": str(tmp_path / "data")},
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        }
    )
    ensure_token_hash_secret(config)
    store = SQLiteMetadataStore(tmp_path / "metadata.sqlite3")
    store.create_auth_token(owner_id="owner-a", token="token-a")
    store.create_auth_token(owner_id="owner-b", token="token-b")
    store.create_auth_token(owner_id="owner-c", token="token-c")
    store.create_auth_token(owner_id="owner-d", token="token-d")
    store.create_auth_token(owner_id="owner-a", token="token-read", scopes=["memory:read"])
    store.create_project(
        project_id="shared-321",
        owner_id="owner-a",
        name="Shared 321",
    )
    store.add_project_member(
        project_id="shared-321", user_id="owner-b", role=PROJECT_ROLE_WRITER
    )
    store.add_project_member(
        project_id="shared-321", user_id="owner-d", role=PROJECT_ROLE_READER
    )
    runtime = mvp_ingestion.RuntimeDependencies(
        embedding_provider=StubEmbedder(),
        metadata_store=store,
        vector_store=InMemoryVectorStore(dimension=1),
        health_state={"mode": "ok", "vector_fallback_active": False},
    )
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config=config,
        ingestion_agent=agent,
    )
    return TestClient(app), store


def test_bearer_auth_enforces_stored_token_scopes(tmp_path) -> None:
    client, _ = _sqlite_auth_client(tmp_path)
    read_only_headers = {"Authorization": "Bearer token-read"}

    search = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers=read_only_headers,
    )
    insert = client.post(
        "/memory/save",
        json=_conversation(),
        headers=read_only_headers,
    )
    save = client.post(
        "/memory/save",
        json=_conversation(),
        headers=read_only_headers,
    )

    assert search.status_code == 200
    assert insert.status_code == 403
    assert save.status_code == 403
    assert 'error="insufficient_scope"' in insert.headers["www-authenticate"]
    assert 'scope="memory:write"' in insert.headers["www-authenticate"]


def test_bearer_auth_protects_memory_routes_without_credentials(tmp_path) -> None:
    client, _ = _sqlite_auth_client(tmp_path)
    requests = [
        ("GET", "/operator/memory/projects", None),
        ("GET", "/operator/memory/projects/default", None),
        ("GET", "/operator/memory/projects/shared-321", None),
        ("POST", "/memory/save", _conversation()),
        ("POST", "/memory/save", _conversation()),
        ("POST", "/operator/memory/search", {"query": "hello"}),
        ("POST", "/operator/memory/retrieve", {"id": "11111111-1111-4111-8111-111111111111"}),
        ("POST", "/memory/ask", {"question": "hello?"}),
        ("POST", "/operator/memory/facts/search", {"subject": "user"}),
        ("POST", "/operator/memory/profile/get", {"subject": "user"}),
        (
            "POST",
            "/operator/memory/facts/supersede",
            {
                "fact_id": "11111111-1111-4111-8111-111111111111",
                "superseded_by": "22222222-2222-4222-8222-222222222222",
            },
        ),
        ("POST", "/operator/memory/pending/approve", {"id": "11111111-1111-4111-8111-111111111111"}),
        ("POST", "/operator/memory/pending/reject", {"id": "11111111-1111-4111-8111-111111111111"}),
    ]

    for method, path, body in requests:
        response = client.request(method, path, json=body) if body else client.request(method, path)
        assert response.status_code == 401, (method, path, response.text)
        assert 'error="invalid_request"' in response.headers["www-authenticate"]


def test_bearer_auth_rejects_expired_and_revoked_tokens(tmp_path) -> None:
    client, store = _sqlite_auth_client(tmp_path)
    store.create_auth_token(
        owner_id="owner-a",
        token="token-expired",
        expires_at="2000-01-01T00:00:00Z",
    )
    revoked = store.create_auth_token(owner_id="owner-a", token="token-revoked")
    assert store.revoke_auth_token(str(revoked["token_id"])) is not None

    for token in ("token-expired", "token-revoked"):
        response = client.post(
            "/operator/memory/search",
            json={"query": "hello"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 401
        assert 'error="invalid_token"' in response.headers["www-authenticate"]
        assert token not in response.text
        assert token not in response.headers["www-authenticate"]


def test_memory_insert_200() -> None:
    client = _client()
    response = client.post("/memory/save", json=_conversation())
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_memory_save_200_returns_bounded_receipt() -> None:
    client = _client()
    response = client.post("/memory/save", json=_conversation())

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "id": response.json()["id"],
        "outcome": "created",
        "deduplicated": False,
        "appended_messages": 0,
        "review_state": "active",
    }


def test_health_and_ready_are_public_and_redacted() -> None:
    metrics.reset()
    client = _client()

    health = client.get("/health")
    ready = client.get("/ready")

    assert health.status_code == 200
    assert ready.status_code == 200
    assert health.json()["status"] == "ok"
    assert ready.json()["status"] == "ok"
    assert ready.json()["mode"] == "ok"
    assert ready.json()["metadata_provider"] == "sqlite"
    assert ready.json()["vector_provider"] == "memory"
    assert ready.json()["embedding_provider"] == "local"
    assert ready.json()["telemetry_enabled"] is False
    assert "content_hash" not in str(health.json())
    assert "content_hash" not in str(ready.json())
    snapshot = metrics.snapshot()
    assert snapshot["counters"]["memory_api_requests_total{route=/health,status_code=200}"] == 1
    assert snapshot["counters"]["memory_api_requests_total{route=/ready,status_code=200}"] == 1
    assert snapshot["gauges"]["memory_health_mode{mode=ok}"] == 1.0


def test_observability_endpoint_is_public_and_redacted() -> None:
    client = _client()

    response = client.get("/observability")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["observability"]["logging"]["format"] == "text"
    assert body["observability"]["telemetry_enabled"] is False
    assert body["observability"]["tracing"] == {
        "enabled": False,
        "configured": False,
        "exporter": None,
        "protocol": None,
        "error_type": None,
    }
    assert body["observability"]["metrics"] == {
        "enabled": False,
        "configured": False,
        "exporter": None,
        "protocol": None,
        "error_type": None,
    }
    assert body["observability"]["embedding_readiness_probe"] is False
    assert body["runtime"]["mode"] == "ok"
    assert "content_hash" not in str(body)


def test_configured_request_id_header_is_echoed() -> None:
    runtime = _runtime()
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config={
            "observability": {"logging": {"request_id_header": "x-correlation-id"}},
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        },
        ingestion_agent=agent,
    )
    client = TestClient(app)

    response = client.get("/health", headers={"x-correlation-id": "release-docs-check"})

    assert response.status_code == 200
    assert response.headers["x-correlation-id"] == "release-docs-check"
    assert "x-request-id" not in response.headers


def test_public_base_url_normalizes_internal_mcp_slash_redirect() -> None:
    runtime = _runtime()
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config={
            "api": {"public_base_url": "https://memory.example.com"},
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        },
        ingestion_agent=agent,
    )
    client = TestClient(app, base_url="http://memory.example.com")

    response = client.get("/mcp", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "https://memory.example.com/mcp/"


def test_bearer_auth_rejects_missing_and_invalid_tokens() -> None:
    client, _ = _auth_client()

    health = client.get("/health")
    missing = client.post("/operator/memory/search", json={"query": "hello"})
    invalid = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": "Bearer wrong"},
    )
    mcp_missing = client.post("/mcp/")

    assert health.status_code == 200
    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert mcp_missing.status_code == 401
    assert missing.headers["www-authenticate"].startswith("Bearer")


def test_multipart_import_preserves_hermes_session_boundaries_and_safe_receipts() -> None:
    client, store, _ = _import_client()
    export = (_IMPORT_FIXTURES / "hermes_sessions_anonymized.jsonl").read_bytes()

    response = client.post(
        "/operator/memory/import",
        data={"parser": "hermes-session-jsonl"},
        files={"file": ("ignored/server/path.jsonl", export, "application/x-ndjson")},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["parser"] == "hermes-session-jsonl"
    assert body["schema_applied"] is False
    assert body["conversation_count"] == 2
    assert body["processed"] == 2
    assert body["inserted"] == 2
    assert [result["index"] for result in body["results"]] == [0, 1]
    assert all(result["status"] == "inserted" for result in body["results"])
    serialized = json.dumps(body)
    assert "garden login" not in serialized
    assert "fictional gate" not in serialized
    assert len(store.rows) == 2
    assert {
        row["metadata"]["source_session_id"] for row in store.rows.values()
    } == {"hermes-session-synthetic", "hermes-session-telegram-synthetic"}


def test_multipart_import_schema_override_matches_cli_contract() -> None:
    client, store, _ = _import_client()
    export = json.dumps(
        {
            "session_key": "api-custom-session",
            "created_at": 1791450000000,
            "turns": [
                {"speaker": "human", "body": "Remember the violet lighthouse."},
                {"speaker": "ai", "body": "I will remember it."},
            ],
        }
    ).encode()
    schema = {
        "version": 1,
        "message_container": "turns",
        "session_id_field": "session_key",
        "role_field": "speaker",
        "content_field": "body",
        "role_map": {"human": "user", "ai": "assistant"},
        "timestamp": {"field": "created_at", "format": "unix_milliseconds"},
    }

    response = client.post(
        "/operator/memory/import",
        data={
            "parser": "hermes-session-jsonl",
            "source": "reviewed-hermes",
            "title": "Reviewed custom session",
        },
        files={
            "file": ("custom.jsonl", export, "application/x-ndjson"),
            "schema": (
                "schema.json",
                json.dumps(schema).encode(),
                "application/json",
            ),
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema_applied"] is True
    assert body["schema_version"] == 1
    assert body["schema_fingerprint"].startswith("sha256:")
    assert "turns" not in json.dumps(body)
    stored = next(iter(store.rows.values()))
    assert stored["source"] == "reviewed-hermes"
    assert stored["title"] == "Reviewed custom session"
    assert stored["metadata"]["source_session_id"] == "api-custom-session"
    assert stored["metadata"]["import_schema_applied"] is True
    assert stored["metadata"]["import_schema_fingerprint"] == body["schema_fingerprint"]
    assert stored["messages"][0]["text"] == "Remember the violet lighthouse."


@pytest.mark.parametrize(
    ("parser", "fixture_name", "media_type"),
    [
        ("claude-code-session-jsonl", "claude_code_session_anonymized.jsonl", "application/x-ndjson"),
        ("codex-rollout-jsonl", "codex_rollout_anonymized.jsonl", "application/x-ndjson"),
        ("copilot-activity-csv", "copilot_activity_anonymized.csv", "text/csv"),
        ("copilot-cli-events-jsonl", "copilot_cli_events_v1_anonymized.jsonl", "application/x-ndjson"),
        ("deepseek-harness-session-jsonl", "deepseek_harness_session_v4_anonymized.jsonl", "application/x-ndjson"),
        ("deepseek-share-json", "deepseek_share_anonymized.json", "application/json"),
        ("droid-exec-json", "droid_exec_one_shot_anonymized.json", "application/json"),
        ("gemini-cli-session-json", "gemini_cli_export_session_anonymized.json", "application/json"),
        ("hermes-session-jsonl", "hermes_sessions_anonymized.jsonl", "application/x-ndjson"),
        ("opencode-session-json", "opencode_session_anonymized.json", "application/json"),
        ("pi-session-jsonl", "pi_session_anonymized.jsonl", "application/x-ndjson"),
        ("qwen-code-session-export", "qwen_code_session_anonymized.json", "application/json"),
    ],
)
def test_multipart_import_supports_registered_export_parsers(
    parser: str, fixture_name: str, media_type: str
) -> None:
    client, _, _ = _import_client()

    response = client.post(
        "/operator/memory/import",
        data={"parser": parser},
        files={"file": (fixture_name, (_IMPORT_FIXTURES / fixture_name).read_bytes(), media_type)},
    )

    assert response.status_code == 200, response.text
    assert response.json()["parser"] == parser


def test_multipart_deepseek_share_rejects_account_export_without_echoing_content() -> None:
    client, _, _ = _import_client()
    fixture_name = "deepseek_account_export_shape_synthetic.json"

    response = client.post(
        "/operator/memory/import",
        data={"parser": "deepseek-share-json"},
        files={
            "file": (
                fixture_name,
                (_IMPORT_FIXTURES / fixture_name).read_bytes(),
                "application/json",
            )
        },
    )

    assert response.status_code == 400
    assert "account data exports are not supported" in response.text
    assert "Synthetic" not in response.text


def test_multipart_import_supports_manual_plain_text() -> None:
    client, _, _ = _import_client()
    response = client.post(
        "/operator/memory/import",
        data={"parser": "manual"},
        files={
            "file": (
                "transcript.txt",
                b"User: Remember the copper moon.\nAssistant: Remembered.",
                "text/plain",
            )
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["conversation_count"] == 1


def test_multipart_import_requires_write_scope_for_bearer_and_oauth() -> None:
    bearer, _ = _auth_client()
    missing = bearer.post(
        "/operator/memory/import",
        data={"parser": "manual"},
        files={"file": ("chat.txt", b"User: hi", "text/plain")},
    )
    accepted = bearer.post(
        "/operator/memory/import",
        data={"parser": "manual"},
        files={"file": ("chat.txt", b"User: hi", "text/plain")},
        headers={"Authorization": "Bearer token-a"},
    )
    oauth = _oauth_client()
    read_only = oauth.post(
        "/operator/memory/import",
        data={"parser": "manual"},
        files={"file": ("chat.txt", b"User: hi", "text/plain")},
        headers={"Authorization": f"Bearer {_oauth_token(scope='memory:read')}"},
    )

    assert missing.status_code == 401
    assert accepted.status_code == 200, accepted.text
    assert read_only.status_code == 403
    assert read_only.headers[AUTH_REQUIRED_SCOPES_HEADER] == "memory:write"


@pytest.mark.parametrize(
    ("data", "files", "status", "message"),
    [
        (
            {"parser": "manual"},
            {"schema": ("schema.json", b'{"version":1}', "application/json")},
            400,
            "file must be supplied",
        ),
        ({}, {"file": ("chat.txt", b"User: hi", "text/plain")}, 400, "parser is required"),
        ({"parser": "unknown"}, {"file": ("chat.txt", b"User: hi", "text/plain")}, 400, "unknown importer"),
        ({"parser": "manual"}, {"file": ("chat.txt", b"", "text/plain")}, 400, "must not be empty"),
        ({"parser": "manual"}, {"file": ("chat.png", b"pixels", "image/png")}, 415, "unsupported file media type"),
        ({"parser": "manual"}, {"file": ("chat.txt", b"\xff\xfe", "text/plain")}, 400, "valid UTF-8"),
    ],
)
def test_multipart_import_rejects_invalid_fields_and_files(
    data: dict[str, str], files: dict[str, tuple[str, bytes, str]], status: int, message: str
) -> None:
    client, _, _ = _import_client()

    response = client.post("/operator/memory/import", data=data, files=files)

    assert response.status_code == status
    assert message in response.text


def test_multipart_import_rejects_duplicate_and_unknown_form_fields() -> None:
    client, _, _ = _import_client()
    duplicate = client.post(
        "/operator/memory/import",
        files=[
            ("parser", (None, "manual")),
            ("parser", (None, "manual")),
            ("file", ("chat.txt", b"User: hi", "text/plain")),
        ],
    )
    unknown = client.post(
        "/operator/memory/import",
        data={"parser": "manual", "path": "/server/secret"},
        files={"file": ("chat.txt", b"User: hi", "text/plain")},
    )

    assert duplicate.status_code == 400
    assert "duplicate multipart field: parser" in duplicate.text
    assert unknown.status_code == 400
    assert "unknown multipart field: path" in unknown.text


def test_multipart_import_rejects_malformed_body_and_non_multipart_content() -> None:
    client, _, _ = _import_client()
    malformed = client.post(
        "/operator/memory/import",
        content=b"not-a-valid-boundary",
        headers={"Content-Type": "multipart/form-data; boundary=broken"},
    )
    wrong_type = client.post(
        "/operator/memory/import", content=b"{}", headers={"Content-Type": "application/json"}
    )

    assert malformed.status_code == 400
    assert wrong_type.status_code == 415


@pytest.mark.parametrize(
    "schema",
    [
        b"not-json",
        b'{"version":2}',
        b'{"version":1,"unknown_secret_field":true}',
        b'{"version":1,"url":"https://private.example.com/schema"}',
    ],
)
def test_multipart_import_rejects_invalid_schema(schema: bytes) -> None:
    client, _, _ = _import_client()
    response = client.post(
        "/operator/memory/import",
        data={"parser": "hermes-session-jsonl"},
        files={
            "file": (
                "session.jsonl",
                b'{"id":"session","messages":[{"role":"user","content":"hi"}]}',
                "application/x-ndjson",
            ),
            "schema": ("schema.json", schema, "application/json"),
        },
    )

    assert response.status_code == 400
    assert "schema" in response.text
    assert "unknown_secret_field" not in response.text
    assert "private.example.com" not in response.text


def test_multipart_import_rejects_schema_for_unsupported_parser() -> None:
    client, _, _ = _import_client()
    response = client.post(
        "/operator/memory/import",
        data={"parser": "manual", "schema": '{"version":1}'},
        files={"file": ("chat.txt", b"User: hi", "text/plain")},
    )

    assert response.status_code == 400
    assert "manual does not support schema overrides" in response.text


def test_multipart_import_enforces_schema_and_request_size_limits() -> None:
    client, _, _ = _import_client()
    oversized_schema = b'{"version":1,"role_field":"' + (b"x" * 65_536) + b'"}'
    schema_response = client.post(
        "/operator/memory/import",
        data={"parser": "hermes-session-jsonl"},
        files={
            "file": (
                "session.jsonl",
                b'{"id":"session","messages":[{"role":"user","content":"hi"}]}',
                "application/x-ndjson",
            ),
            "schema": ("schema.json", oversized_schema, "application/json"),
        },
    )
    request_response = client.post(
        "/operator/memory/import",
        content=b"tiny",
        headers={
            "Content-Type": "multipart/form-data; boundary=x",
            "Content-Length": "20250001",
        },
    )

    assert schema_response.status_code == 413
    assert "schema exceeds" in schema_response.text
    assert request_response.status_code == 413
    assert "request exceeds" in request_response.text


def test_multipart_import_enforces_file_part_limit(monkeypatch) -> None:
    from memory.api import import_service

    monkeypatch.setattr(import_service, "MAX_IMPORT_FILE_BYTES", 10)
    client, _, _ = _import_client()
    response = client.post(
        "/operator/memory/import",
        data={"parser": "manual"},
        files={"file": ("chat.txt", b"User: more than ten bytes", "text/plain")},
    )

    assert response.status_code == 413
    assert "file exceeds 10 bytes" in response.text


def test_multipart_import_preserves_owner_isolation(tmp_path) -> None:
    client, _ = _sqlite_auth_client(tmp_path)
    imported = client.post(
        "/operator/memory/import",
        data={"parser": "manual"},
        files={
            "file": (
                "chat.txt",
                b"User: Remember the private bronze garden.\nAssistant: Remembered.",
                "text/plain",
            )
        },
        headers={"Authorization": "Bearer token-a"},
    )
    memory_id = imported.json()["results"][0]["id"]
    owner_a = client.post(
        "/operator/memory/retrieve",
        json={"id": memory_id},
        headers={"Authorization": "Bearer token-a"},
    )
    owner_b = client.post(
        "/operator/memory/retrieve",
        json={"id": memory_id},
        headers={"Authorization": "Bearer token-b"},
    )

    assert imported.status_code == 200, imported.text
    assert owner_a.status_code == 200
    assert owner_b.status_code == 404


def test_multipart_import_parses_all_sessions_before_inserting(monkeypatch) -> None:
    client, _, agent = _import_client()
    calls = 0

    async def fake_ingest(*args, **kwargs):
        nonlocal calls
        calls += 1
        return {"status": "ok", "id": "unexpected"}

    monkeypatch.setattr(agent, "ingest_messages", fake_ingest)
    response = client.post(
        "/operator/memory/import",
        data={"parser": "hermes-session-jsonl"},
        files={
            "file": (
                "sessions.jsonl",
                b'{"id":"valid","messages":[{"role":"user","content":"hi"}]}\n{bad}',
                "application/x-ndjson",
            )
        },
    )

    assert response.status_code == 400
    assert calls == 0


def test_multipart_import_validates_all_sessions_before_inserting(monkeypatch) -> None:
    client, _, agent = _import_client()
    validations = 0
    insertions = 0

    async def fake_validate(*args, **kwargs):
        nonlocal validations
        validations += 1
        if validations == 2:
            raise jsonschema.ValidationError("private invalid payload detail")

    async def fake_ingest(*args, **kwargs):
        nonlocal insertions
        insertions += 1
        return {"status": "ok", "id": "unexpected"}

    monkeypatch.setattr(agent, "validate_messages", fake_validate)
    monkeypatch.setattr(agent, "ingest_messages", fake_ingest)
    export = (_IMPORT_FIXTURES / "hermes_sessions_anonymized.jsonl").read_bytes()
    response = client.post(
        "/operator/memory/import",
        data={"parser": "hermes-session-jsonl"},
        files={"file": ("sessions.jsonl", export, "application/x-ndjson")},
    )

    assert response.status_code == 400
    assert validations == 2
    assert insertions == 0
    assert "private invalid payload detail" not in response.text


def test_multipart_import_returns_indexed_receipt_after_partial_storage_failure(
    monkeypatch,
) -> None:
    client, _, agent = _import_client()
    calls = 0

    async def fake_ingest(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("private provider failure detail")
        return {"status": "ok", "id": "first-memory", "deduplicated": False}

    monkeypatch.setattr(agent, "ingest_messages", fake_ingest)
    export = (_IMPORT_FIXTURES / "hermes_sessions_anonymized.jsonl").read_bytes()
    response = client.post(
        "/operator/memory/import",
        data={"parser": "hermes-session-jsonl"},
        files={"file": ("sessions.jsonl", export, "application/x-ndjson")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partial"
    assert body["processed"] == 2
    assert body["inserted"] == 1
    assert body["failed"] == 1
    assert body["results"] == [
        {
            "index": 0,
            "id": "first-memory",
            "status": "inserted",
            "deduplicated": False,
        },
        {"index": 1, "status": "error", "error_code": "insert_failed"},
    ]
    assert "private provider failure detail" not in response.text


def test_import_api_reports_reimport_outcomes_without_private_details(monkeypatch) -> None:
    client, _, agent = _import_client()
    outcomes: list[dict[str, object] | Exception] = [
        {"status": "ok", "id": "memory-1"},
        {"status": "ok", "id": "memory-1", "deduplicated": True},
        {"status": "ok", "id": "memory-1", "appended_messages": 2},
        {"status": "ok", "id": "memory-1", "stale": True},
        ValueError("duplicate_conflict: private middle-edit content"),
    ]

    async def fake_ingest(*args, **kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(agent, "ingest_messages", fake_ingest)
    export = (_IMPORT_FIXTURES / "opencode_session_anonymized.json").read_bytes()
    bodies = []
    for _ in range(5):
        response = client.post(
            "/operator/memory/import",
            data={"parser": "opencode-session-json"},
            files={"file": ("session.json", export, "application/json")},
        )
        assert response.status_code == 200
        bodies.append(response.json())

    assert [body["results"][0]["status"] for body in bodies] == [
        "inserted",
        "deduplicated",
        "appended",
        "stale",
        "conflict",
    ]
    assert bodies[2]["results"][0]["appended_messages"] == 2
    assert bodies[4]["status"] == "partial"
    assert bodies[4]["conflicted"] == 1
    assert "private middle-edit content" not in json.dumps(bodies)


def test_multipart_import_preserves_save_intent_policies() -> None:
    strict, strict_store, _ = _import_client(insert_policy="require_save_intent")
    pending, pending_store, _ = _import_client(insert_policy="review_pending")
    request = {
        "data": {"parser": "manual"},
        "files": {"file": ("chat.txt", b"User: remember the amber arch", "text/plain")},
    }

    strict_response = strict.post("/operator/memory/import", **request)
    pending_response = pending.post("/operator/memory/import", **request)

    assert strict_response.status_code == 400
    assert "save_intent_required" in strict_response.text
    assert strict_store.rows == {}
    assert pending_response.status_code == 200, pending_response.text
    assert pending_response.json()["results"][0]["status"] == "pending_review"
    assert len(pending_store.rows) == 1


def test_multipart_import_is_documented_in_openapi() -> None:
    schema = _client().get("/openapi.json").json()
    operation = schema["paths"]["/operator/memory/import"]["post"]
    request_body = operation["requestBody"]["content"]["multipart/form-data"]["schema"]

    assert set(request_body["required"]) == {"file", "parser"}
    assert set(request_body["properties"]) == {
        "file",
        "parser",
        "schema",
        "source",
        "title",
    }


def test_oauth_protected_resource_metadata_is_public_and_secret_free() -> None:
    client = _oauth_client()

    root_response = client.get("/.well-known/oauth-protected-resource")
    response = client.get("/.well-known/oauth-protected-resource/mcp")
    authorization_server = client.get("/.well-known/oauth-authorization-server")

    assert root_response.status_code == 200
    assert root_response.json()["resource"] == "https://memory.example.com/mcp"
    assert response.status_code == 200
    body = response.json()
    assert body["resource"] == "https://memory.example.com/mcp"
    assert body["authorization_servers"] == ["https://auth.example.com"]
    assert "memory:read" in body["scopes_supported"]
    assert authorization_server.status_code == 200
    authorization_body = authorization_server.json()
    assert authorization_body["issuer"] == "https://memory.example.com"
    assert authorization_body["authorization_endpoint"] == "https://memory.example.com/oauth/authorize"
    assert authorization_body["token_endpoint"] == "https://memory.example.com/oauth/token"
    assert authorization_body["registration_endpoint"] == "https://memory.example.com/oauth/register"
    assert authorization_body["code_challenge_methods_supported"] == ["S256"]
    assert authorization_body["protected_resources"] == ["https://memory.example.com/mcp"]
    assert "memory:read" in authorization_body["scopes_supported"]
    assert "test-secret" not in str({"resource": body, "authorization": authorization_body})


def test_oauth_auth_rejects_missing_wrong_audience_and_query_tokens(
    caplog,
) -> None:
    client = _oauth_client()
    wrong_audience = _oauth_token(aud="https://other.example.com/mcp")
    expired = _oauth_token(exp=int(time.time()) - 1)
    query_token_value = _oauth_token()

    missing = client.post("/operator/memory/search", json={"query": "hello"})
    wrong = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {wrong_audience}"},
    )
    with caplog.at_level(logging.INFO):
        query_token = client.post(
            f"/operator/memory/search?access_token={query_token_value}",
            json={"query": "hello"},
        )
    expired_response = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {expired}"},
    )

    for response in (missing, wrong, query_token, expired_response):
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        assert 'resource_metadata="https://memory.example.com/.well-known/oauth-protected-resource"' in challenge
        assert "memory:read" in challenge
    assert wrong_audience not in str(wrong.json())
    assert query_token_value not in caplog.text
    assert wrong_audience not in caplog.text


def test_oauth_auth_accepts_valid_token_and_enforces_scopes() -> None:
    client = _oauth_client()
    read_token = _oauth_token(scope="memory:read")
    full_token = _oauth_token()

    read_response = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {read_token}"},
    )
    write_response = client.post(
        "/memory/save",
        json=_conversation(),
        headers={"Authorization": f"Bearer {read_token}"},
    )
    full_response = client.post(
        "/memory/save",
        json=_conversation(),
        headers={"Authorization": f"Bearer {full_token}"},
    )

    assert read_response.status_code == 200
    assert write_response.status_code == 403
    challenge = write_response.headers["www-authenticate"]
    assert 'error="insufficient_scope"' in challenge
    assert 'scope="memory:write"' in challenge
    assert write_response.headers[AUTH_ERROR_CODE_HEADER] == "insufficient_scope"
    assert write_response.headers[AUTH_REQUIRED_SCOPES_HEADER] == "memory:write"
    assert write_response.headers[AUTH_MISSING_SCOPES_HEADER] == "memory:write"
    write_error = write_response.json()
    assert write_error["detail"] == "Forbidden"
    assert write_error["error_code"] == "insufficient_scope"
    assert write_error["required_scopes"] == ["memory:write"]
    assert write_error["granted_scopes"] == ["memory:read"]
    assert write_error["missing_scopes"] == ["memory:write"]
    assert "Client tool approval" in write_error["error_message"]
    assert "MCP client/server auth configuration" in write_error["auth_config_hint"]
    assert full_response.status_code == 200


def test_external_oidc_auth_uses_provider_metadata_and_keycloak_role_scopes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, key, store = _external_oidc_client(monkeypatch, tmp_path)
    read_token = _external_oidc_token(key)
    writer_token = _external_oidc_token(
        key,
        realm_access={"roles": ["memory-user", "memory-writer"]},
    )

    metadata = client.get("/.well-known/oauth-protected-resource/mcp")
    ready = client.get("/ready")
    search = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {read_token}"},
    )
    denied = client.post(
        "/memory/save",
        json=_conversation(),
        headers={"Authorization": f"Bearer {read_token}"},
    )
    inserted = client.post(
        "/memory/save",
        json=_conversation(),
        headers={"Authorization": f"Bearer {writer_token}"},
    )

    assert metadata.status_code == 200
    assert metadata.json()["authorization_servers"] == [
        "https://keycloak.example.test/realms/home"
    ]
    assert ready.status_code == 200
    assert ready.json()["connect_ui"]["external_oidc"] == {
        "enabled": True,
        "issuer": "https://keycloak.example.test/realms/home",
        "discovery_url": (
            "https://keycloak.example.test/realms/home/.well-known/openid-configuration"
        ),
        "jwks_configured": False,
        "audience": "ai-memory-hub",
        "provider_ready": True,
    }
    assert search.status_code == 200
    assert denied.status_code == 403
    assert inserted.status_code == 200
    with sqlite3.connect(store.db_path) as conn:
        identity = conn.execute(
            "SELECT provider, provider_subject, user_id, username, email, display_name "
            "FROM oauth_identities"
        ).fetchone()
    assert identity is not None
    assert identity[0].startswith("oidc_")
    assert "keycloak.example.test" not in identity[0]
    assert identity[1] == "keycloak-user-a"
    assert identity[2].startswith("oidc:")
    assert identity[3:] == ("alice", "alice@example.test", "Alice Example")


def test_external_oidc_domain_allowlist_rejects_unverified_identity_before_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, key, store = _external_oidc_client(
        monkeypatch,
        tmp_path,
        allowed_domains=["example.test"],
    )

    response = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={
            "Authorization": (
                "Bearer "
                + _external_oidc_token(key, omit_claims=("email_verified",))
            )
        },
    )

    assert response.status_code == 401
    with sqlite3.connect(store.db_path) as conn:
        identity_count = conn.execute("SELECT COUNT(*) FROM oauth_identities").fetchone()
    assert identity_count == (0,)


def test_external_oidc_refreshes_changed_profile_claims_without_changing_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, key, store = _external_oidc_client(monkeypatch, tmp_path)

    first = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {_external_oidc_token(key)}"},
    )
    updated = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={
            "Authorization": f"Bearer {_external_oidc_token(key, preferred_username='alice-2', name='Alice Updated', email='updated@example.test')}"
        },
    )
    missing = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={
            "Authorization": f"Bearer {_external_oidc_token(key, preferred_username=None, name=None, email=None)}"
        },
    )

    with sqlite3.connect(store.db_path) as conn:
        rows = conn.execute(
            "SELECT user_id, username, email, display_name FROM oauth_identities"
        ).fetchall()

    assert first.status_code == 200
    assert updated.status_code == 200
    assert missing.status_code == 200
    assert len(rows) == 1
    assert rows[0][0].startswith("oidc:")
    assert rows[0][1:] == ("alice-2", "updated@example.test", "Alice Updated")


def test_external_oidc_provider_failure_is_reported_without_failing_hub_readiness(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, _key, _store = _external_oidc_client(monkeypatch, tmp_path)
    requests: list[str] = []

    async def fetch(url: str) -> None:
        requests.append(url)
        return None

    monkeypatch.setattr(external_oidc, "_fetch_json", fetch)

    first = client.get("/ready")
    second = client.get("/ready")

    assert first.status_code == 200
    assert first.json()["status"] == "ok"
    assert first.json()["connect_ui"]["external_oidc"]["provider_ready"] is False
    assert second.json()["connect_ui"]["external_oidc"]["provider_ready"] is False
    assert len(requests) == 1


def test_external_oidc_auth_rejects_wrong_audience(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, key, _store = _external_oidc_client(monkeypatch, tmp_path)
    token = _external_oidc_token(key, aud="another-service")

    response = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 401
    assert response.json()["auth_mode"] == "oidc_resource_server"
    assert "keycloak-user-a" not in response.text


def test_hub_oauth_token_cannot_widen_claim_scopes_from_stored_context(tmp_path) -> None:
    client, store = _sqlite_oauth_client(tmp_path)
    token = _hub_oauth_token(scope="memory:read")
    store.create_auth_token(owner_id="owner-a", token=token, scopes=["memory:read", "memory:write"])

    search = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {token}"},
    )
    insert = client.post(
        "/memory/save",
        json=_conversation(),
        headers={"Authorization": f"Bearer {token}"},
    )

    assert search.status_code == 200
    assert insert.status_code == 403
    assert 'error="insufficient_scope"' in insert.headers["www-authenticate"]


def test_external_oauth_token_cannot_borrow_stored_context_scopes(tmp_path) -> None:
    client, store = _sqlite_oauth_client(tmp_path)
    token = _oauth_token(scope="memory:read")
    store.create_auth_token(owner_id="owner-a", token=token, scopes=["memory:read", "memory:write"])

    search = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {token}"},
    )
    insert = client.post(
        "/memory/save",
        json=_conversation(),
        headers={"Authorization": f"Bearer {token}"},
    )

    assert search.status_code == 200
    assert insert.status_code == 403
    assert 'error="insufficient_scope"' in insert.headers["www-authenticate"]


def test_hub_oauth_token_rejects_stored_owner_mismatch(tmp_path) -> None:
    client, store = _sqlite_oauth_client(tmp_path)
    token = _hub_oauth_token(sub="owner-a")
    store.create_auth_token(owner_id="owner-b", token=token)

    response = client.post(
        "/operator/memory/search",
        json={"query": "hello"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["www-authenticate"]


def test_oauth_auth_protects_mcp_initialize(caplog) -> None:
    initialize_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0.1"},
        },
    }

    with _oauth_client() as client, caplog.at_level(logging.INFO):
        missing = client.post("/mcp/", json=initialize_payload)
        wrong_scope = client.post(
            "/mcp/",
            json=initialize_payload,
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {_oauth_token(scope='memory:write')}",
            },
        )
        valid = client.post(
            "/mcp/",
            json=initialize_payload,
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {_oauth_token(scope='memory:read')}",
            },
        )

    assert missing.status_code == 401
    missing_challenge = missing.headers["www-authenticate"]
    assert (
        'resource_metadata="https://memory.example.com/.well-known/oauth-protected-resource/mcp"'
        in missing_challenge
    )
    assert 'scope="memory:read memory:write"' in missing_challenge
    assert missing.headers[AUTH_ERROR_CODE_HEADER] == "invalid_request"
    assert missing.headers[AUTH_REQUIRED_SCOPES_HEADER] == "memory:read"
    missing_body = missing.json()
    assert missing_body["detail"] == "Unauthorized"
    assert missing_body["error_code"] == "invalid_request"
    assert missing_body["required_scopes"] == ["memory:read"]
    assert missing_body["auth_mode"] == "oauth_resource_server"
    assert (
        missing_body["resource_metadata"]
        == "https://memory.example.com/.well-known/oauth-protected-resource/mcp"
    )
    assert "Authorization: Bearer" in missing_body["error_message"]
    assert "MCP client/server auth configuration" in missing_body["auth_config_hint"]
    assert wrong_scope.status_code == 403
    assert wrong_scope.headers[AUTH_ERROR_CODE_HEADER] == "insufficient_scope"
    assert wrong_scope.headers[AUTH_REQUIRED_SCOPES_HEADER] == "memory:read"
    assert wrong_scope.headers[AUTH_MISSING_SCOPES_HEADER] == "memory:read"
    wrong_scope_body = wrong_scope.json()
    assert wrong_scope_body["detail"] == "Forbidden"
    assert wrong_scope_body["error_code"] == "insufficient_scope"
    assert wrong_scope_body["required_scopes"] == ["memory:read"]
    assert wrong_scope_body["granted_scopes"] == ["memory:write"]
    assert wrong_scope_body["missing_scopes"] == ["memory:read"]
    assert "Client tool approval" in wrong_scope_body["error_message"]
    auth_error_records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "http_request_error"
        and getattr(record, "path", None) == "/mcp/"
    ]
    assert any(
        getattr(record, "error_code", None) == "invalid_request"
        and getattr(record, "required_scopes", None) == "memory:read"
        for record in auth_error_records
    )
    assert any(
        getattr(record, "error_code", None) == "insufficient_scope"
        and getattr(record, "missing_scopes", None) == "memory:read"
        for record in auth_error_records
    )
    assert valid.status_code == 200
    assert valid.headers.get("mcp-session-id")


def test_oauth_auth_accepts_mcp_tools_list_with_session() -> None:
    initialize_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0.1"},
        },
    }
    token = _oauth_token(scope="memory:read")
    base_headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }

    with _oauth_client() as client:
        initialize = client.post("/mcp/", json=initialize_payload, headers=base_headers)
        session_id = initialize.headers.get("mcp-session-id")
        tools_list = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers={**base_headers, "Mcp-Session-Id": session_id or ""},
        )

    assert initialize.status_code == 200
    assert session_id
    assert tools_list.status_code == 200
    tools = _mcp_event_result(tools_list.text)["tools"]
    assert isinstance(tools, list)
    tools_by_name = {
        tool["name"]: tool for tool in tools if isinstance(tool, dict) and "name" in tool
    }
    assert set(tools_by_name) == {"memory_save", "memory_ask"}
    save = tools_by_name["memory_save"]
    save_annotations = save["annotations"]
    assert save_annotations["readOnlyHint"] is False
    assert save_annotations["destructiveHint"] is False
    assert save_annotations["idempotentHint"] is False
    save_auth = save["_meta"]["ai-memory-hub/auth"]
    assert save_auth["auth_mode"] == "oauth_resource_server"
    assert save_auth["required_scopes"] == ["memory:read", "memory:write"]
    assert save_auth["write_scope"] == "memory:write"
    assert "deduplicated" in save_auth["retry_behavior"]
    ask = tools_by_name["memory_ask"]
    assert ask["annotations"]["readOnlyHint"] is True
    ask_auth = ask["_meta"]["ai-memory-hub/auth"]
    assert ask_auth["required_scopes"] == ["memory:read"]
    assert "write_scope" not in ask_auth


def test_oauth_mcp_write_tool_requires_write_scope() -> None:
    initialize_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0.1"},
        },
    }
    token = _oauth_token(scope="memory:read")
    base_headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }
    payload = _conversation()

    with _oauth_client() as client:
        initialize = client.post("/mcp/", json=initialize_payload, headers=base_headers)
        session_id = initialize.headers.get("mcp-session-id")
        insert = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "memory_save",
                    "arguments": {"conversation_json": payload},
                },
            },
            headers={**base_headers, "Mcp-Session-Id": session_id or ""},
        )
        read_ask = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_ask",
                    "arguments": {"question": "hello", "top_k": 5},
                },
            },
            headers={**base_headers, "Mcp-Session-Id": session_id or ""},
        )

    assert initialize.status_code == 200
    assert insert.status_code == 200
    insert_payload = _mcp_result_payload(insert.text)
    assert insert_payload["status"] == "error"
    assert insert_payload["error_code"] == "insufficient_scope"
    assert insert_payload["required_scope"] == "memory:write"
    assert insert_payload["required_scopes"] == ["memory:write"]
    assert insert_payload["granted_scopes"] == ["memory:read"]
    assert insert_payload["auth_mode"] == "oauth_resource_server"
    assert "Client tool approval" in insert_payload["error_message"]
    assert "MCP auth token" in insert_payload["error_message"]
    assert (
        insert_payload["auth_config_path"]
        == "api.auth / api.oauth.scopes_supported / MCP client Authorization bearer token"
    )
    assert "MCP client/server auth configuration" in insert_payload["auth_config_hint"]
    assert read_ask.status_code == 200
    assert _mcp_result_payload(read_ask.text)["status"] == "ok"


def test_bearer_auth_stamps_owner_and_isolates_memory() -> None:
    client, store = _auth_client()
    owner_a_headers = {"Authorization": "Bearer token-a"}
    owner_b_headers = {"Authorization": "Bearer token-b"}
    owner_a_payload = _conversation()
    owner_a_payload["metadata"]["owner_id"] = "client-supplied"
    owner_a_payload["messages"] = [
        {"role": "user", "text": "I own a blue compact camera."}
    ]
    owner_b_payload = _conversation()
    owner_b_payload["id"] = "11111111-1111-4111-8111-111111111111"
    owner_b_payload["messages"] = [
        {"role": "user", "text": "I own a red Fender camera."}
    ]

    insert_a = client.post("/memory/save", json=owner_a_payload, headers=owner_a_headers)
    insert_b = client.post("/memory/save", json=owner_b_payload, headers=owner_b_headers)
    search_a = client.post("/operator/memory/search", json={"query": "camera"}, headers=owner_a_headers)
    search_b = client.post("/operator/memory/search", json={"query": "camera"}, headers=owner_b_headers)
    retrieve_cross = client.post(
        "/operator/memory/retrieve", json={"id": owner_a_payload["id"]}, headers=owner_b_headers
    )
    ask_a = client.post(
        "/memory/ask", json={"question": "What camera do I own?"}, headers=owner_a_headers
    )
    ask_b = client.post(
        "/memory/ask", json={"question": "What camera do I own?"}, headers=owner_b_headers
    )

    assert insert_a.status_code == 200
    assert insert_b.status_code == 200
    assert store.rows[owner_a_payload["id"]]["metadata"]["owner_id"] == "owner-a"
    assert search_a.json()["results"][0]["id"] == owner_a_payload["id"]
    assert owner_a_payload["id"] not in {row["id"] for row in search_b.json()["results"]}
    assert retrieve_cross.status_code == 404
    assert "blue compact camera" in ask_a.json()["answer"]
    assert "red Fender" in ask_b.json()["answer"]


def test_bearer_auth_exposes_visible_project_helpers(tmp_path) -> None:
    client, _ = _sqlite_auth_client(tmp_path)
    owner_a_headers = {"Authorization": "Bearer token-a"}
    owner_b_headers = {"Authorization": "Bearer token-b"}
    owner_c_headers = {"Authorization": "Bearer token-c"}

    owner_a_projects = client.get("/operator/memory/projects", headers=owner_a_headers)
    owner_b_shared = client.get("/operator/memory/projects/shared-321", headers=owner_b_headers)
    owner_c_shared = client.get("/operator/memory/projects/shared-321", headers=owner_c_headers)
    owner_a_default = client.get("/operator/memory/projects/default", headers=owner_a_headers)

    assert owner_a_projects.status_code == 200
    project_ids = {project["id"] for project in owner_a_projects.json()["results"]}
    assert "shared-321" in project_ids
    default_project = owner_a_default.json()["project"]
    assert default_project["id"] in project_ids
    assert default_project["id"].startswith("private-")
    assert owner_b_shared.status_code == 200
    assert owner_b_shared.json()["project"]["id"] == "shared-321"
    assert owner_b_shared.json()["project"]["role"] == PROJECT_ROLE_WRITER
    assert owner_c_shared.status_code == 403
    assert owner_a_default.status_code == 200
    assert default_project["is_default"] is True

def test_bearer_auth_allows_shared_project_collaboration(tmp_path) -> None:
    client, store = _sqlite_auth_client(tmp_path)
    owner_a_headers = {"Authorization": "Bearer token-a"}
    owner_b_headers = {"Authorization": "Bearer token-b"}
    owner_c_headers = {"Authorization": "Bearer token-c"}
    owner_d_headers = {"Authorization": "Bearer token-d"}
    private_payload = _conversation()
    private_payload["messages"] = [
        {"role": "user", "text": "Jane private note mentions cobalt."}
    ]
    shared_payload = _conversation()
    shared_payload["id"] = "11111111-1111-4111-8111-111111111111"
    shared_payload["project_id"] = "shared-321"
    shared_payload["messages"] = [
        {"role": "user", "text": "Shared project 321 codename is Velvet Lantern."}
    ]

    private_insert = client.post(
        "/memory/save", json=private_payload, headers=owner_a_headers
    )
    shared_insert = client.post(
        "/memory/save", json=shared_payload, headers=owner_a_headers
    )
    owner_b_shared_search = client.post(
        "/operator/memory/search",
        json={"query": "Velvet Lantern", "project_id": "shared-321"},
        headers=owner_b_headers,
    )
    owner_b_default_search = client.post(
        "/operator/memory/search", json={"query": "cobalt"}, headers=owner_b_headers
    )
    owner_c_shared_search = client.post(
        "/operator/memory/search",
        json={"query": "Velvet Lantern", "project_id": "shared-321"},
        headers=owner_c_headers,
    )
    reader_write = client.post(
        "/memory/save",
        json={**_conversation(), "project_id": "shared-321"},
        headers=owner_d_headers,
    )

    assert private_insert.status_code == 200
    assert shared_insert.status_code == 200
    assert store.get(shared_payload["id"])["metadata"]["project_id"] == "shared-321"
    assert owner_b_shared_search.status_code == 200
    assert owner_b_shared_search.json()["results"][0]["id"] == shared_payload["id"]
    assert owner_b_default_search.status_code == 200
    assert owner_b_default_search.json()["results"] == []
    assert owner_c_shared_search.status_code == 403
    assert reader_write.status_code == 403


def test_bearer_project_denials_cover_http_routes_without_leaking_text(tmp_path) -> None:
    client, store = _sqlite_auth_client(tmp_path)
    store.create_auth_token(owner_id="owner-e", token="token-e")
    store.create_project(
        project_id="other-999",
        owner_id="owner-e",
        name="Other Hidden Project",
        description="classified project metadata",
    )
    phrase = "other project sapphire phrase"
    hidden_payload = _conversation()
    hidden_payload["id"] = "22222222-2222-4222-8222-222222222222"
    hidden_payload["project_id"] = "other-999"
    hidden_payload["messages"] = [
        {"role": "user", "text": f"The sealed project phrase is {phrase}."}
    ]
    owner_e_headers = {"Authorization": "Bearer token-e"}
    seed = client.post("/memory/save", json=hidden_payload, headers=owner_e_headers)
    assert seed.status_code == 200, seed.text
    memory_id = seed.json()["id"]

    forbidden = [phrase, "Other Hidden Project", "classified project metadata"]
    for token in ("token-a", "token-b", "token-c", "token-d"):
        headers = {"Authorization": f"Bearer {token}"}
        denied = [
            client.get("/operator/memory/projects/other-999", headers=headers),
            client.post(
                "/operator/memory/search",
                json={"query": phrase, "project_id": "other-999"},
                headers=headers,
            ),
            client.post(
                "/memory/ask",
                json={"question": phrase, "project_id": "other-999"},
                headers=headers,
            ),
            client.post(
                "/operator/memory/retrieve",
                json={"id": memory_id, "project_id": "other-999"},
                headers=headers,
            ),
            client.post(
                "/memory/save",
                json={**_conversation(), "project_id": "other-999"},
                headers=headers,
            ),
            client.post(
                "/operator/memory/facts/search",
                json={"subject": "user", "project_id": "other-999"},
                headers=headers,
            ),
            client.post(
                "/operator/memory/profile/get",
                json={"subject": "user", "project_id": "other-999"},
                headers=headers,
            ),
            client.post(
                "/operator/memory/facts/supersede",
                json={
                    "fact_id": "11111111-1111-4111-8111-111111111111",
                    "superseded_by": "22222222-2222-4222-8222-222222222222",
                    "project_id": "other-999",
                },
                headers=headers,
            ),
        ]
        for response in denied:
            assert response.status_code == 403, (token, response.text)
            for value in forbidden:
                assert value not in response.text

    owner_a_headers = {"Authorization": "Bearer token-a"}
    hidden_retrieve = client.post(
        "/operator/memory/retrieve", json={"id": memory_id}, headers=owner_a_headers
    )
    hidden_search = client.post(
        "/operator/memory/search", json={"query": phrase}, headers=owner_a_headers
    )
    hidden_ask = client.post(
        "/memory/ask", json={"question": phrase}, headers=owner_a_headers
    )

    assert hidden_retrieve.status_code == 404
    assert hidden_search.status_code == 200
    assert hidden_search.json()["results"] == []
    assert hidden_ask.status_code == 200
    assert hidden_ask.json()["answer_basis"] == "not_found"
    for response in (hidden_retrieve, hidden_search, hidden_ask):
        for value in forbidden:
            assert value not in response.text


def test_bearer_mcp_project_denial_matches_http_without_leaking_text(tmp_path) -> None:
    client, _ = _sqlite_auth_client(tmp_path)
    owner_a_headers = {"Authorization": "Bearer token-a"}
    phrase = "shared project hidden mcp phrase"
    shared_payload = _conversation()
    shared_payload["messages"] = [{"role": "user", "text": phrase}]
    shared_payload["project_id"] = "shared-321"
    with client:
        seed = client.post("/memory/save", json=shared_payload, headers=owner_a_headers)
        assert seed.status_code == 200, seed.text

        initialize_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0.1"},
            },
        }
        base_headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer token-c",
        }
        initialize = client.post("/mcp/", json=initialize_payload, headers=base_headers)
        session_id = initialize.headers.get("mcp-session-id")
        assert initialize.status_code == 200
        assert session_id

        for request_id, name, arguments in (
            (
                2,
                "memory_ask",
                {"question": phrase, "project_id": "shared-321"},
            ),
            (
                3,
                "memory_save",
                {"conversation_json": _conversation(), "project_id": "shared-321"},
            ),
        ):
            response = client.post(
                "/mcp/",
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                headers={**base_headers, "Mcp-Session-Id": session_id},
            )
            payload = _mcp_result_payload(response.text)
            assert payload["status"] == "error"
            assert payload["error_code"] == "permission_denied"
            assert phrase not in json.dumps(payload)


def test_api_memory_operations_record_audit_events_with_request_id(tmp_path) -> None:
    client, store = _sqlite_auth_client(tmp_path)
    headers = {"Authorization": "Bearer token-a", "x-request-id": "req-audit-http"}
    payload = _conversation()
    payload["messages"] = [
        {"role": "user", "text": "Audit trail remembers the Europa mission."}
    ]

    insert = client.post("/memory/save", json=payload, headers=headers)
    memory_id = insert.json()["id"]
    search = client.post(
        "/operator/memory/search",
        json={"query": "Europa mission"},
        headers=headers,
    )
    retrieve = client.post(
        "/operator/memory/retrieve",
        json={"id": memory_id},
        headers=headers,
    )

    assert insert.status_code == 200
    assert search.status_code == 200
    assert retrieve.status_code == 200
    events = store.list_audit_events(actor_id="owner-a", limit=20)
    event_types = [event["event_type"] for event in events]
    assert "memory.inserted" in event_types
    assert "memory.searched" in event_types
    assert "memory.retrieved" in event_types
    searched = next(event for event in events if event["event_type"] == "memory.searched")
    assert searched["request_id"] == "req-audit-http"
    assert searched["source_surface"] == "http"
    assert searched["metadata"]["query_hash"].startswith("sha256:")
    assert "Europa" not in json.dumps(searched["metadata"])


def test_api_project_access_denied_records_audit_event(tmp_path) -> None:
    client, store = _sqlite_auth_client(tmp_path)

    response = client.post(
        "/operator/memory/search",
        json={"query": "Velvet Lantern", "project_id": "shared-321"},
        headers={"Authorization": "Bearer token-c", "x-request-id": "req-denied"},
    )

    assert response.status_code == 403
    events = store.list_audit_events(
        event_type="project.access_denied",
        actor_id="owner-c",
    )
    assert len(events) == 1
    assert events[0]["project_id"] == "shared-321"
    assert events[0]["request_id"] == "req-denied"
    assert events[0]["reason_code"] == "missing_project_role"
    assert events[0]["metadata"] == {"required_role": PROJECT_ROLE_READER}


def test_memory_insert_400_on_invalid_schema() -> None:
    client = _client()
    bad_payload = _conversation()
    bad_payload.pop("messages")

    response = client.post("/memory/save", json=bad_payload)
    assert response.status_code == 400


def test_memory_insert_rejects_cross_project_lineage(tmp_path) -> None:
    client, _store = _sqlite_auth_client(tmp_path)
    headers = {"Authorization": "Bearer token-a"}
    parent = _conversation()
    parent["metadata"]["handoff_at"] = "2026-01-01T00:00:00Z"
    assert client.post("/memory/save", json=parent, headers=headers).status_code == 200

    child = _conversation()
    child["id"] = "22222222-2222-4222-8222-222222222222"
    child["messages"] = [{"role": "user", "text": "Continue shared work"}]
    child["project_id"] = "shared-321"
    child["metadata"].update(
        {
            "handoff_at": "2026-01-02T00:00:00Z",
            "parent_conversation_id": parent["id"],
        }
    )

    response = client.post("/memory/save", json=child, headers=headers)

    assert response.status_code == 400
    assert "lineage_parent_not_accessible" in response.text


def test_memory_search_and_retrieve() -> None:
    client = _client()
    payload = _conversation()
    payload["metadata"].update(
        {
            "handoff_at": "2026-01-03T17:00:00Z",
            "source_client": "codex-cli",
            "source_session_id": "session-1",
        }
    )
    client.post("/memory/save", json=payload)

    search = client.post("/operator/memory/search", json={"query": "hello", "top_k": 3})
    assert search.status_code == 200
    assert search.json()["status"] == "ok"

    handoffs = client.post(
        "/operator/memory/search", json={"query": "hello", "handoff_only": True}
    )
    assert handoffs.status_code == 200
    assert [row["id"] for row in handoffs.json()["results"]] == [payload["id"]]

    provenance = client.post(
        "/operator/memory/search",
        json={
            "query": "hello",
            "source_client": "codex-cli",
            "source_session_id": "session-1",
        },
    )
    assert provenance.status_code == 200
    assert [row["id"] for row in provenance.json()["results"]] == [payload["id"]]

    retrieve = client.post("/operator/memory/retrieve", json={"id": payload["id"]})
    assert retrieve.status_code == 200
    assert retrieve.json()["memory"]["id"] == payload["id"]
    assert "hash" not in retrieve.json()["memory"]["messages"][0]
    assert "conversation_hash" not in retrieve.json()["memory"]["metadata"]


def test_search_and_ask_apply_shared_natural_language_query_plan() -> None:
    client = _client()
    chatgpt = _conversation()
    opencode = _conversation()
    opencode["id"] = "22222222-2222-4222-8222-222222222222"
    opencode["source"] = "opencode"
    opencode["timestamp"] = "2026-02-01T00:00:00Z"
    opencode["messages"] = [{"role": "user", "text": "hello from opencode"}]
    client.post("/memory/save", json=chatgpt)
    client.post("/memory/save", json=opencode)

    natural_query = (
        "find my ChatGPT conversations about hello "
        "from 2026-01-01 to 2026-01-01"
    )
    search = client.post(
        "/operator/memory/search",
        json={"query": natural_query, "include_query_plan": True},
    )
    ask = client.post(
        "/memory/ask",
        json={"question": natural_query, "include_query_plan": True},
    )

    assert search.status_code == 200
    assert ask.status_code == 200
    for body in (search.json(), ask.json()):
        assert [row["id"] for row in body["results"]] == [chatgpt["id"]]
        plan = body["diagnostics"]["query_plan"]
        assert plan["semantic_query"] == "hello"
        assert plan["filters"]["source"] == "chatgpt"
        assert plan["filters"]["date_from"] == "2026-01-01T00:00:00Z"
        assert plan["filters"]["date_to"] == "2026-01-01T23:59:59.999999Z"
        assert "owner_id" not in plan
        assert "project_id" not in plan


def test_memory_ask() -> None:
    client = _client()
    payload = _conversation()
    client.post("/memory/save", json=payload)

    ask = client.post("/memory/ask", json={"question": "what did I say?", "top_k": 3})
    assert ask.status_code == 200
    body = ask.json()
    assert body["status"] == "ok"
    assert "answer" in body
    assert len(body["results"]) == 1
    assert body["results"][0]["id"] == payload["id"]
    assert body["results"][0]["text"] == "hello"
    assert "hash" not in body["results"][0]["conversation"]["messages"][0]
    assert isinstance(body["citations"], list)
    assert body["citations"][0]["id"] == body["results"][0]["id"]
    assert body["citations"][0]["text"] == body["results"][0]["text"]


def test_memory_ask_returns_historical_user_questions_with_interpreted_scope() -> None:
    client = _client()
    hermes = _conversation()
    hermes["source"] = "hermes"
    hermes["timestamp"] = "2026-08-24T10:00:00Z"
    hermes["metadata"]["thread_id"] = "hermes-august"
    hermes["messages"] = [
        {"role": "user", "text": "Which fictional GPU should the project use?"},
        {"role": "assistant", "text": "This answer must not appear as a question item."},
        {"role": "user", "text": "What benchmark should I run next?"},
    ]
    distractor = _conversation()
    distractor["id"] = "22222222-2222-4222-8222-222222222222"
    distractor["source"] = "codex"
    distractor["timestamp"] = "2026-08-24T10:00:00Z"
    distractor["messages"] = [{"role": "user", "text": "Wrong source question?"}]
    client.post("/memory/save", json=hermes)
    client.post("/memory/save", json=distractor)

    ask = client.post(
        "/memory/ask",
        json={
            "question": (
                "What was I asking Hermes from 2026-08-01 to 2026-08-31?"
            ),
            "top_k": 5,
        },
    )

    assert ask.status_code == 200
    body = ask.json()
    assert [item["text"] for item in body["answer"]] == [
        "Which fictional GPU should the project use?",
        "What benchmark should I run next?",
    ]
    assert len(body["citations"]) == 2
    assert body["citations"][0]["source"] == "hermes"
    assert body["interpreted_scope"] == {
        "source": "hermes",
        "date_from": "2026-08-01T00:00:00Z",
        "date_to": "2026-08-31T23:59:59.999999Z",
        "intent": "historical_user_questions",
    }


def test_memory_ask_accepts_conversation_filters() -> None:
    client = _client()
    first = _conversation()
    second = _conversation()
    second["id"] = "22222222-2222-4222-8222-222222222222"
    second["source"] = "opencode"
    second["timestamp"] = "2026-01-02T00:00:00Z"
    second["messages"] = [{"role": "user", "text": "hello from opencode"}]
    second["metadata"] = {
        "imported_at": "2026-01-02T00:00:00Z",
        "tags": ["shared"],
        "thread_id": "thread-opencode",
        "source_client": "opencode",
        "source_session_id": "opencode-session-1",
    }
    client.post("/memory/save", json=first)
    client.post("/memory/save", json=second)

    ask = client.post(
        "/memory/ask",
        json={
            "question": "hello",
            "top_k": 5,
            "source": "opencode",
            "tags": ["shared"],
            "thread_id": "thread-opencode",
            "source_client": "opencode",
            "source_session_id": "opencode-session-1",
        },
    )

    assert ask.status_code == 200
    body = ask.json()
    assert body["status"] == "ok"
    assert [row["id"] for row in body["results"]] == [second["id"]]


def test_provenance_filter_does_not_bypass_project_authorization(tmp_path) -> None:
    client, _store = _sqlite_auth_client(tmp_path)

    response = client.post(
        "/operator/memory/search",
        json={
            "query": "Velvet Lantern",
            "project_id": "shared-321",
            "source_client": "codex-cli",
        },
        headers={"Authorization": "Bearer token-c"},
    )

    assert response.status_code == 403


def test_memory_ask_accepts_context_budget() -> None:
    client = _client()
    payload = _conversation()
    client.post("/memory/save", json=payload)

    ask = client.post(
        "/memory/ask",
        json={"question": "what did I say?", "top_k": 3, "max_context_tokens": 100},
    )

    assert ask.status_code == 200
    body = ask.json()
    assert body["status"] == "ok"
    assert body["context_tokens_used"] <= 100
    assert body["chunks_selected"] == 1
    assert body["chunks_dropped"] == 0
    assert body["tokenizer_used"] in {"heuristic", "tiktoken:cl100k_base"}


def test_memory_ask_returns_ephemeral_handoff_packet() -> None:
    client = _client()
    payload = _conversation()
    payload["messages"] = [
        {"role": "assistant", "text": "handoffapi Next step: review the cited change"}
    ]
    client.post("/memory/save", json=payload)

    ask = client.post(
        "/memory/ask",
        json={
            "question": "what was happening with handoffapi?",
            "result_mode": "handoff",
            "max_context_tokens": 100,
        },
    )

    assert ask.status_code == 200
    body = ask.json()
    assert body["answer_basis"] == "handoff"
    assert body["handoff"]["next_steps"][0]["text"] == "review the cited change"
    assert body["handoff"]["next_steps"][0]["citations"]
    assert body["handoff"]["context_tokens_used"] <= 100
    assert body["handoff"]["resume_hint"]["immediate_next_action"]["citations"]
    assert body["handoff"]["resume_hint"]["evidence_state"] in {
        "current",
        "incomplete",
        "stale",
    }


def test_memory_fact_endpoints() -> None:
    client = _client()
    payload = _conversation()
    payload["messages"] = [
        {"role": "user", "text": "I own a compact camera with zoom lens, cherry."}
    ]
    client.post("/memory/save", json=payload)

    facts = client.post(
        "/operator/memory/facts/search",
        json={"subject": "user", "predicate": "owns_item"},
    )
    profile = client.post("/operator/memory/profile/get", json={"subject": "user"})
    ask = client.post("/memory/ask", json={"question": "What camera do I own?"})

    assert facts.status_code == 200
    assert facts.json()["results"][0]["predicate"] == "owns_item"
    assert facts.json()["results"][0]["source_quality"] == "direct_user_statement"
    assert facts.json()["results"][0]["last_confirmed_at"] == facts.json()["results"][0]["updated_at"]
    assert profile.status_code == 200
    assert profile.json()["facts"][0]["object"] == facts.json()["results"][0]["object"]
    ask_body = ask.json()
    assert ask_body["answer_basis"] == "fact_layer"
    assert ask_body["confidence_reason"] == "Extracted from a direct user statement."
    assert ask_body["evidence"][0]["type"] == "fact"
    assert ask_body["structured_evidence"]["results"] == []
    assert ask_body["facts"][0]["last_confirmed_at"] == ask_body["facts"][0]["updated_at"]
