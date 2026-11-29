from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey
from starlette.requests import Request

from memory.api import connect_service, external_oidc
from memory.api.connect_service import (
    IMPORT_HOOK_MATRIX,
    ClientVerificationStatus,
    ImportHookStatus,
    client_snippet_models,
    import_hook_models,
    mcp_url_for_config,
    validate_import_hook_matrix,
)
from memory.api.server import create_app
from memory.backend.metadata_store import SQLiteMetadataStore
from memory.backend.vector_store import InMemoryVectorStore
from memory.config import parse_config
from memory.ingestion import mvp_ingestion
from memory.ingestion.mvp_ingestion_agent import MVPIngestionAgent


class StubEmbedder(mvp_ingestion.EmbeddingProvider):
    dimension: int = 32

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(text))] * self.dimension for text in texts]


def _client(
    tmp_path: Path,
    monkeypatch,
    *,
    allowed_domains: list[str] | None = None,
    passport: dict[str, object] | None = None,
    api_auth: str = "oauth_resource_server",
    oidc: dict[str, object] | None = None,
    observability: dict[str, object] | None = None,
    health_state: dict[str, object] | None = None,
) -> TestClient:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "google-client-secret")
    monkeypatch.setenv("META_CLIENT_ID", "meta-client-id")
    monkeypatch.setenv("META_CLIENT_SECRET", "meta-client-secret")
    monkeypatch.setenv("X_CLIENT_ID", "x-client-id")
    monkeypatch.setenv("X_CLIENT_SECRET", "x-client-secret")
    monkeypatch.setenv("AMH_SESSION_SECRET", "session-secret")
    connect_config: dict[str, object] = {
        "google": {
            "enabled": True,
            "allowed_domains": allowed_domains or [],
        }
    }
    if passport is not None:
        connect_config = {"passport": passport}
    store = SQLiteMetadataStore(tmp_path / "metadata.sqlite3")
    runtime = mvp_ingestion.RuntimeDependencies(
        embedding_provider=StubEmbedder(),
        metadata_store=store,
        vector_store=InMemoryVectorStore(dimension=32),
        health_state=health_state
        or {
            "mode": "ok",
            "metadata_provider": "sqlite",
            "vector_provider": "memory",
            "vector_fallback_active": False,
            "embedding": {"provider": "local", "model": "local", "dimension": 32},
            "embedding_health": {"provider": "local", "status": "ok"},
        },
    )
    agent = MVPIngestionAgent(
        config={"providers": {"agent": "mvp"}, "interfaces": {"api": "true"}},
        runtime=runtime,
    )
    app = create_app(
        config={
            "api": {
                "auth": api_auth,
                "public_base_url": "https://memory.example.com",
                "oauth": {
                    "authorization_servers": ["https://memory.example.com"],
                    "jwt_secret": "oauth-secret-for-connect-ui-tests",
                }
                if api_auth == "oauth_resource_server"
                else {},
                "oidc": oidc or {},
                "connect": connect_config,
            },
            "observability": observability or {},
            "paths": {"data_dir": str(tmp_path / "data")},
            "providers": {"embeddings": "local", "vector_db": "in_memory"},
        },
        ingestion_agent=agent,
    )
    app.state.google_oauth_exchange = _google_exchange
    return TestClient(app, base_url="https://memory.example.com")


async def _google_exchange(**kwargs):
    return {
        "iss": "https://accounts.google.com",
        "aud": "google-client-id",
        "sub": "google-subject-a",
        "email": "Alice@Example.com",
        "name": "Alice Example",
        "hd": "example.com",
        "nonce": str(kwargs.get("nonce") or ""),
        "exp": int(time.time()) + 300,
        "iat": int(time.time()),
    }


async def _google_exchange_b(**kwargs):
    return {
        "iss": "https://accounts.google.com",
        "aud": "google-client-id",
        "sub": "google-subject-b",
        "email": "bob@example.com",
        "name": "Bob Example",
        "hd": "example.com",
        "nonce": str(kwargs.get("nonce") or ""),
        "exp": int(time.time()) + 300,
        "iat": int(time.time()),
    }


async def _meta_exchange(**kwargs):
    _ = kwargs
    return {
        "iss": "https://meta.example.com",
        "aud": "meta-client-id",
        "sub": "meta-subject-a",
        "email": "meta@example.com",
        "name": "Meta User",
        "exp": int(time.time()) + 300,
    }


def _approve_pending_authorization(browser: TestClient, callback: Any) -> Any:
    assert callback.status_code == 303
    assert callback.headers["location"] == "/connect"
    consent = browser.get("/connect")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', consent.text)
    assert consent.status_code == 200
    assert "Authorize local client" in consent.text
    assert csrf is not None
    return browser.post(
        "/oauth/authorize/approve",
        data={"csrf_token": csrf.group(1)},
        follow_redirects=False,
    )


class _OAuthHTTPResponse:
    def __init__(self, payload: dict[str, object], *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict[str, object]:
        return self._payload


class _OAuthHTTPClient:
    token_requests: list[dict[str, object]] = []

    def __init__(
        self, *, id_token: str, jwks: dict[str, object] | None = None, post_status: int = 200
    ) -> None:
        self.id_token = id_token
        self.jwks = jwks or {"keys": []}
        self.post_status = post_status

    async def __aenter__(self) -> "_OAuthHTTPClient":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def post(
        self, _url: str, *, data: dict[str, object], headers: dict[str, str]
    ) -> _OAuthHTTPResponse:
        _ = headers
        self.token_requests.append(dict(data))
        return _OAuthHTTPResponse({"id_token": self.id_token}, status_code=self.post_status)

    async def get(self, url: str, *, headers: dict[str, str]) -> _OAuthHTTPResponse:
        _ = headers
        if url == "https://accounts.google.com/.well-known/openid-configuration":
            return _OAuthHTTPResponse(
                {
                    "issuer": "https://accounts.google.com",
                    "jwks_uri": "https://accounts.google.com/oauth2/v3/certs",
                }
            )
        if url == "https://accounts.google.com/oauth2/v3/certs":
            return _OAuthHTTPResponse(self.jwks)
        return _OAuthHTTPResponse({}, status_code=404)


def _disable_google_exchange_override(client: TestClient) -> None:
    client.app.state._state.pop("google_oauth_exchange", None)


def _install_oidc_httpx(monkeypatch, *, id_token: str, jwks: dict[str, object]) -> None:
    import httpx

    _OAuthHTTPClient.token_requests = []
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: _OAuthHTTPClient(id_token=id_token, jwks=jwks),
    )


def _signed_google_id_token(
    key: RSAKey, *, nonce: str, claims: dict[str, object] | None = None
) -> str:
    now = int(time.time())
    payload = {
        "iss": "https://accounts.google.com",
        "aud": "google-client-id",
        "sub": "google-subject-a",
        "email": "Alice@Example.com",
        "name": "Alice Example",
        "hd": "example.com",
        "nonce": nonce,
        "exp": now + 300,
        "iat": now,
    }
    if claims:
        payload.update(claims)
    return jwt.encode({"alg": "RS256", "kid": "google-key-a"}, payload, key)


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _mcp_oauth_authorization_code(
    client: TestClient,
    *,
    state: str = "test-state",
    redirect_uri: str = "http://127.0.0.1:49152/oauth/callback",
) -> dict[str, object]:
    verifier = f"{state}-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
    register = client.post(
        "/oauth/register",
        json={
            "client_name": "Test MCP client",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
    )
    assert register.status_code == 201
    client_id = register.json()["client_id"]
    authorize = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "state": state,
            "scope": "memory:read memory:write",
            "resource": "https://memory.example.com/mcp",
        },
        follow_redirects=False,
    )
    google_state = re.search(r"[?&]state=([^&]+)", authorize.headers["location"])
    assert authorize.status_code == 303
    assert google_state is not None

    browser = TestClient(client.app, base_url="https://memory.example.com")
    browser.cookies.update(client.cookies)
    callback = browser.get(
        f"/auth/google/callback?code=fake-code&state={google_state.group(1)}",
        follow_redirects=False,
    )
    approval = _approve_pending_authorization(browser, callback)
    redirect = urlparse(approval.headers["location"])
    params = parse_qs(redirect.query)
    assert approval.status_code == 303
    assert params["state"] == [state]
    return {
        "client_id": client_id,
        "code": params["code"][0],
        "redirect_uri": redirect_uri,
        "verifier": verifier,
    }


def _mcp_oauth_token_response(
    client: TestClient,
    *,
    state: str = "test-state",
    redirect_uri: str = "http://127.0.0.1:49152/oauth/callback",
    redeem_client: TestClient | None = None,
) -> dict[str, object]:
    authorization = _mcp_oauth_authorization_code(
        client,
        state=state,
        redirect_uri=redirect_uri,
    )
    token = (redeem_client or client).post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": authorization["code"],
            "redirect_uri": redirect_uri,
            "client_id": authorization["client_id"],
            "code_verifier": authorization["verifier"],
        },
    )
    assert token.status_code == 200
    return {
        "client_id": authorization["client_id"],
        "redirect_uri": redirect_uri,
        "verifier": authorization["verifier"],
        "token": token.json(),
    }


def _mcp_oauth_token(client: TestClient, *, state: str = "test-state") -> str:
    response = _mcp_oauth_token_response(client, state=state)
    token = response["token"]
    assert isinstance(token, dict)
    return str(token["access_token"])


def test_mcp_url_uses_request_host_when_no_public_base_url() -> None:
    config = parse_config({"api": {"auth": "none", "host": "127.0.0.1", "port": 8000}})
    request = Request(
        {
            "type": "http",
            "scheme": "https",
            "server": ("preview.example.com", 443),
            "path": "/connect",
            "headers": [(b"host", b"preview.example.com")],
        }
    )

    assert mcp_url_for_config(config, request=request) == "https://preview.example.com/mcp"


def test_mcp_url_prefers_configured_resource_and_public_base_url() -> None:
    request = Request(
        {
            "type": "http",
            "scheme": "https",
            "server": ("preview.example.com", 443),
            "path": "/connect",
            "headers": [(b"host", b"preview.example.com")],
        }
    )
    public_config = parse_config(
        {"api": {"auth": "none", "public_base_url": "https://memory.example.com"}}
    )
    resource_config = parse_config(
        {
            "api": {
                "auth": "none",
                "public_base_url": "https://memory.example.com",
                "oauth": {"resource": "https://resource.example.net/custom-mcp"},
            }
        }
    )

    assert mcp_url_for_config(public_config, request=request) == "https://memory.example.com/mcp"
    assert mcp_url_for_config(resource_config, request=request) == (
        "https://resource.example.net/custom-mcp"
    )


def test_copilot_cli_snippet_is_verified() -> None:
    snippets = client_snippet_models(mcp_url="https://memory.example.com/mcp")
    copilot = next(snippet for snippet in snippets if snippet["name"] == "Copilot CLI")

    assert copilot["status"] == ClientVerificationStatus.VERIFIED.value
    assert copilot["snippet"] == (
        "copilot mcp add --transport http ai-memory-hub https://memory.example.com/mcp"
    )


def test_connect_ui_lists_new_client_snippet_statuses() -> None:
    snippets = client_snippet_models(mcp_url="https://memory.example.com/mcp")
    snippets_by_name = {snippet["name"]: snippet for snippet in snippets}

    assert snippets_by_name["Droid"]["status"] == ClientVerificationStatus.VERIFIED.value
    assert snippets_by_name["Droid"]["snippet"] == (
        "droid mcp add ai-memory-hub-local https://memory.example.com/mcp --type http"
    )
    assert (
        snippets_by_name["DeepSeek Harness"]["status"] == ClientVerificationStatus.UNVERIFIED.value
    )
    assert "name: '@deepseek-ai/dsh-mcp-client'" in snippets_by_name["DeepSeek Harness"]["snippet"]
    assert "serverName: ai-memory-hub-local" in snippets_by_name["DeepSeek Harness"]["snippet"]
    assert "url: https://memory.example.com/mcp" in snippets_by_name["DeepSeek Harness"]["snippet"]
    assert "Bearer ${process.env.MCP_TOKEN}" in snippets_by_name["DeepSeek Harness"]["snippet"]
    assert snippets_by_name["Qwen Code"]["status"] == (ClientVerificationStatus.UNVERIFIED.value)
    assert snippets_by_name["Qwen Code"]["snippet"] == (
        "qwen mcp add --transport http ai-memory-hub-local https://memory.example.com/mcp"
    )


def test_import_hook_models_match_current_matrix() -> None:
    hooks = import_hook_models()
    hooks_by_name = {hook["name"]: hook for hook in hooks}

    assert len(hooks) == 8
    assert hooks_by_name["Codex CLI and app"] == {
        "name": "Codex CLI and app",
        "status": "Implemented",
        "verified_version": "0.152.0",
        "trigger": "SessionEnd hook",
        "parser": "codex-rollout-jsonl",
        "source": None,
        "parser_label": "codex-rollout-jsonl",
        "docs_url": (
            "https://artemon-line.github.io/ai-memory-hub/latest/import_hooks/"
            "#codex-cli-and-app"
        ),
        "tracking_issue_url": None,
    }
    assert hooks_by_name["Pi"]["status"] == "Implemented"
    assert hooks_by_name["Pi"]["verified_version"] == "0.73.0"
    assert hooks_by_name["Pi"]["trigger"] == "Explicit closed-session upload"
    assert hooks_by_name["Pi"]["parser_label"] == "pi-session-jsonl with source=pi"
    assert hooks_by_name["Pi"]["tracking_issue_url"] is None
    assert hooks_by_name["Hermes Agent"]["status"] == "Implemented"
    assert hooks_by_name["Hermes Agent"]["verified_version"] == "0.22.5"
    assert hooks_by_name["Hermes Agent"]["tracking_issue_url"] is None
    assert hooks_by_name["DeepSeek Harness"]["status"] == "Implemented"
    assert hooks_by_name["DeepSeek Harness"]["verified_version"] == "Session formats 0-4"
    assert hooks_by_name["DeepSeek Harness"]["tracking_issue_url"] is None
    assert hooks_by_name["OpenClaw"]["parser_label"] == (
        "pi-session-jsonl with source=openclaw"
    )
    assert hooks_by_name["OpenClaw"]["status"] == "Implemented"
    assert hooks_by_name["OpenClaw"]["verified_version"] == "2026.10.7"
    assert hooks_by_name["OpenClaw"]["tracking_issue_url"] is None


@pytest.mark.parametrize(
    "field,value,message",
    [
        ("status", "Unknown", "unknown status"),
        ("parser", "unknown-parser", "unknown parser"),
        ("verified_version", "Pending verification", "needs a version pin"),
        ("docs_anchor", "", "invalid documentation anchor"),
    ],
)
def test_import_hook_matrix_rejects_invalid_implemented_entries(
    field: str, value: object, message: str
) -> None:
    invalid = dict(IMPORT_HOOK_MATRIX[0])
    invalid[field] = value

    with pytest.raises(ValueError, match=message):
        validate_import_hook_matrix((invalid,))


def test_import_hook_matrix_rejects_duplicates_and_plans_without_issues() -> None:
    with pytest.raises(ValueError, match="unique"):
        validate_import_hook_matrix((IMPORT_HOOK_MATRIX[0], IMPORT_HOOK_MATRIX[0]))

    planned = dict(IMPORT_HOOK_MATRIX[5])
    planned["status"] = ImportHookStatus.PLANNED
    planned["verified_version"] = "Pending verification"
    planned["tracking_issue"] = None
    with pytest.raises(ValueError, match="tracking issue"):
        validate_import_hook_matrix((planned,))


def test_connect_routes_are_public_secret_free_and_use_configured_mcp_url(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)

    root = client.get("/", follow_redirects=False)
    connect = client.get("/connect")
    css = client.get("/connect/static/connect.css")
    source_signatures = client.get("/connect/static/import_source_signatures.js")
    source_detector = client.get("/connect/static/import_source_detector.js")
    source_suggestions = client.get("/connect/static/import_source_suggestions.js")
    import_script = client.get("/connect/static/import.js")
    import_page = client.get("/connect/import")
    callback = client.get("/auth/google/callback")
    logout = client.post("/auth/logout", follow_redirects=False)

    assert root.status_code == 307
    assert connect.status_code == 200
    assert css.status_code == 200
    assert source_signatures.status_code == 200
    assert source_detector.status_code == 200
    assert source_suggestions.status_code == 200
    assert import_script.status_code == 200
    assert import_page.status_code == 200
    assert "findSignatureMatches" in source_signatures.text
    assert "ImportSourceDetector" in source_detector.text
    assert "detectImportSource" in source_suggestions.text
    assert 'fetchImpl("/operator/memory/import"' in import_script.text
    assert 'fetchImpl("/memory/import"' not in import_script.text
    assert 'action="/operator/memory/import"' not in import_page.text
    assert 'value="codex-rollout-jsonl"' in import_page.text
    assert 'value="manual"' in import_page.text
    assert "20 MB maximum file size" in import_page.text
    assert "100 conversations maximum" in import_page.text
    assert "google-secret" not in import_page.text
    assert "oauth-secret" not in import_page.text
    assert callback.status_code == 400
    assert logout.status_code == 303
    assert "https://memory.example.com/mcp" in connect.text
    assert "google-secret" not in connect.text
    assert "oauth-secret" not in connect.text
    assert "&lt;hub-token&gt;" not in connect.text
    assert "Authorization=Bearer" not in connect.text
    assert "Sign In With Google" not in connect.text
    assert "codex mcp add ai-memory-hub-local --url https://memory.example.com/mcp" in connect.text
    assert (
        "openclaw mcp add ai-memory-hub-local --url https://memory.example.com/mcp "
        "--transport streamable-http --auth oauth"
    ) in connect.text
    assert "openclaw mcp login ai-memory-hub-local" in connect.text
    assert "openclaw mcp login ai-memory-hub-local --code &lt;code&gt;" in connect.text
    assert "copilot mcp add --transport http" in connect.text
    assert (
        "droid mcp add ai-memory-hub-local https://memory.example.com/mcp --type http"
    ) in connect.text
    assert "@deepseek-ai/dsh-mcp-client" in connect.text
    assert "serverName: ai-memory-hub-local" in connect.text
    assert "url: https://memory.example.com/mcp" in connect.text
    assert (
        "qwen mcp add --transport http ai-memory-hub-local https://memory.example.com/mcp"
    ) in connect.text
    assert "--header" not in connect.text
    for client_name in (
        "Codex",
        "Copilot CLI",
        "Pi",
        "OpenCode",
        "Claude",
        "OpenClaw",
        "Droid",
        "DeepSeek Harness",
        "Qwen Code",
        "Gemini CLI",
    ):
        assert client_name in connect.text
    assert "OpenShell" not in connect.text
    assert "Unverified" in connect.text
    assert "OAuth resource server" in connect.text
    assert "Diagnostics" in connect.text
    assert "Metadata store" in connect.text
    assert "sqlite" in connect.text
    assert "Vector store" in connect.text
    assert "memory" in connect.text
    assert "Embeddings" in connect.text
    assert "local / local" in connect.text
    assert "OpenTelemetry traces" in connect.text
    assert "disabled" in connect.text
    assert "Zero-token import hooks" in connect.text
    assert "Codex CLI and app" in connect.text
    assert "0.152.0" in connect.text
    assert "0.22.5" in connect.text
    assert "Session formats 0-4" in connect.text
    assert "pi-session-jsonl with source=pi" in connect.text
    assert "pi-session-jsonl with source=openclaw" in connect.text
    assert (
        "https://artemon-line.github.io/ai-memory-hub/latest/import_hooks/"
        "#codex-cli-and-app"
    ) in connect.text
    assert "https://github.com/Artemon-line/ai-memory-hub/issues/327" not in connect.text
    assert "https://github.com/Artemon-line/ai-memory-hub/issues/328" not in connect.text
    hook_html = connect.text.split('id="import-hooks-title"', 1)[1]
    assert "<textarea" not in hook_html
    assert "MEMORY_API_TOKEN" not in hook_html
    assert "Authorization: Bearer" not in hook_html
    assert "/absolute/path" not in hook_html


def test_import_hook_cards_escape_declarative_metadata(tmp_path, monkeypatch) -> None:
    escaped_hook = dict(IMPORT_HOOK_MATRIX[0])
    escaped_hook.update(
        {
            "name": "<script>alert(1)</script>",
            "status": ImportHookStatus.IMPLEMENTED,
            "verified_version": "<version>",
            "trigger": '"><img src=x onerror=alert(1)>',
        }
    )
    monkeypatch.setattr(connect_service, "IMPORT_HOOK_MATRIX", (escaped_hook,))
    client = _client(tmp_path, monkeypatch)

    page = client.get("/connect")

    assert page.status_code == 200
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "&lt;version&gt;" in page.text
    assert "<img src=x" not in page.text


def test_connect_import_accepts_bearer_token_with_write_scope(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, api_auth="bearer_token")
    SQLiteMetadataStore(tmp_path / "metadata.sqlite3").create_auth_token(
        owner_id="bearer-import-owner",
        token="write-token",
        scopes=["memory:write"],
    )

    page = client.get("/connect/import")
    imported = client.post(
        "/operator/memory/import",
        headers={"Authorization": "Bearer write-token"},
        data={"parser": "manual"},
        files={
            "file": (
                "conversation.txt",
                b"User: Remember the quiet harbor.\nAssistant: Remembered.",
                "text/plain",
            )
        },
    )

    assert page.status_code == 200
    assert 'id="import-token"' in page.text
    assert imported.status_code == 200, imported.text
    assert imported.json()["conversation_count"] == 1


def test_connect_session_import_requires_csrf_and_preserves_owner_isolation(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    alice = TestClient(client.app, base_url="https://memory.example.com")
    start = alice.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = alice.get(f"/auth/google/callback?code=fake-code&state={state}")
    csrf = alice.cookies.get("amh_csrf")
    request = {
        "data": {"parser": "manual"},
        "files": {
            "file": (
                "alice.txt",
                b"User: Remember the silver inlet.\nAssistant: Remembered.",
                "text/plain",
            )
        },
    }

    missing_csrf = alice.post("/operator/memory/import", **request)
    alice_import = alice.post(
        "/operator/memory/import",
        headers={"X-Ai-Memory-Hub-CSRF": str(csrf)},
        **request,
    )

    client.app.state.google_oauth_exchange = _google_exchange_b
    bob = TestClient(client.app, base_url="https://memory.example.com")
    bob_start = bob.get("/auth/google", follow_redirects=False)
    bob_state = parse_qs(urlparse(bob_start.headers["location"]).query)["state"][0]
    bob_callback = bob.get(f"/auth/google/callback?code=fake-code&state={bob_state}")
    bob_csrf = bob.cookies.get("amh_csrf")
    bob_import = bob.post(
        "/operator/memory/import",
        headers={"X-Ai-Memory-Hub-CSRF": str(bob_csrf)},
        data={"parser": "manual"},
        files={
            "file": (
                "bob.txt",
                b"User: Remember the amber cove.\nAssistant: Remembered.",
                "text/plain",
            )
        },
    )

    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        payloads = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM conversations")]
    owners = {payload["metadata"]["owner_id"] for payload in payloads}

    assert callback.status_code == 200
    assert bob_callback.status_code == 200
    assert missing_csrf.status_code == 401
    assert alice_import.status_code == 200, alice_import.text
    assert bob_import.status_code == 200, bob_import.text
    assert len(owners) == 2


def test_logout_rejects_oversized_form_without_revoking_session(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    start = client.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(f"/auth/google/callback?code=fake-code&state={state}")
    csrf_token = client.cookies.get("amh_csrf")
    oversized_body = f"csrf_token={csrf_token}&padding={'x' * 5000}"

    response = client.post(
        "/auth/logout",
        content=oversized_body,
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        revoked_at = conn.execute("SELECT revoked_at FROM web_sessions").fetchone()[0]

    assert start.status_code == 303
    assert callback.status_code == 200
    assert response.status_code == 413
    assert revoked_at is None


def test_logout_accepts_bounded_form_and_revokes_session(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    start = client.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(f"/auth/google/callback?code=fake-code&state={state}")
    csrf_token = client.cookies.get("amh_csrf")

    response = client.post(
        "/auth/logout",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        revoked_at = conn.execute("SELECT revoked_at FROM web_sessions").fetchone()[0]

    assert start.status_code == 303
    assert callback.status_code == 200
    assert response.status_code == 303
    assert revoked_at is not None


def test_logout_rejects_malformed_form_encoding(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/auth/logout",
        content=b"csrf_token=\xff",
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid logout form encoding"


def test_connect_ui_renders_local_no_auth_mode_without_hiding_setup(tmp_path, monkeypatch) -> None:
    client = _client(
        tmp_path,
        monkeypatch,
        api_auth="none",
        observability={
            "tracing": {"enabled": True, "endpoint": "http://otel.example.local:4317"},
            "metrics": {"enabled": True, "endpoint": "http://otel.example.local:4317"},
        },
    )

    connect = client.get("/connect")

    assert connect.status_code == 200
    assert "Local no-auth mode" in connect.text
    assert "loopback or trusted networks" in connect.text
    assert "codex mcp add ai-memory-hub-local --url https://memory.example.com/mcp" in connect.text
    assert "Sign In With Google" not in connect.text
    assert 'href="/auth/google"' not in connect.text
    assert "google-secret" not in connect.text
    assert "oauth-secret" not in connect.text
    assert "OpenTelemetry traces" in connect.text
    assert "OpenTelemetry metrics" in connect.text
    assert "enabled" in connect.text
    assert "http://otel.example.local:4317" not in connect.text


def test_connect_ui_reports_external_oidc_provider_availability(tmp_path, monkeypatch) -> None:
    key = RSAKey.generate_key(2048, parameters={"kid": "key-a", "alg": "RS256"})

    async def fetch(url: str) -> dict[str, object]:
        if url.endswith("openid-configuration"):
            return {
                "issuer": "https://keycloak.example.test/realms/home",
                "jwks_uri": "https://keycloak.example.test/keys",
            }
        return {"keys": [key.as_dict(private=False)]}

    monkeypatch.setattr(external_oidc, "_fetch_json", fetch)
    client = _client(
        tmp_path,
        monkeypatch,
        api_auth="oidc_resource_server",
        oidc={
            "issuer": "https://keycloak.example.test/realms/home",
            "client_id": "ai-memory-hub",
        },
    )

    connect = client.get("/connect")

    assert connect.status_code == 200
    assert "External OIDC resource server" in connect.text
    assert "Identity provider" in connect.text
    assert "Ready" in connect.text


def test_connect_ui_renders_configured_passport_providers(tmp_path, monkeypatch) -> None:
    client = _client(
        tmp_path,
        monkeypatch,
        passport={
            "providers": ["google", "meta", "x"],
            "google": {"enabled": True},
            "meta": {
                "enabled": True,
                "issuer": "https://meta.example.com",
                "authorization_url": "https://meta.example.com/oauth/authorize",
                "token_url": "https://meta.example.com/oauth/token",
            },
            "x": {"enabled": False},
        },
    )

    connect = client.get("/connect")
    ready = client.get("/ready")

    assert connect.status_code == 200
    assert 'href="/auth/google"' not in connect.text
    assert 'href="/auth/meta"' not in connect.text
    assert 'href="/auth/x"' not in connect.text
    passport_status = ready.json()["connect_ui"]["passport"]["providers"]
    assert passport_status["google"]["enabled"] is True
    assert passport_status["meta"]["enabled"] is True
    assert passport_status["x"]["enabled"] is False


def test_configured_meta_passport_route_uses_provider_urls(tmp_path, monkeypatch) -> None:
    client = _client(
        tmp_path,
        monkeypatch,
        passport={
            "providers": ["meta"],
            "meta": {
                "enabled": True,
                "issuer": "https://meta.example.com",
                "authorization_url": "https://meta.example.com/oauth/authorize",
                "token_url": "https://meta.example.com/oauth/token",
                "callback_url": "https://memory.example.com/auth/meta/callback",
            },
        },
    )

    start = client.get("/auth/meta", follow_redirects=False)

    assert start.status_code == 303
    assert start.headers["location"].startswith("https://meta.example.com/oauth/authorize?")
    assert "client_id=meta-client-id" in start.headers["location"]


def test_configured_meta_passport_callback_can_create_isolated_identity(
    tmp_path, monkeypatch
) -> None:
    client = _client(
        tmp_path,
        monkeypatch,
        passport={
            "providers": ["meta"],
            "meta": {
                "enabled": True,
                "issuer": "https://meta.example.com",
                "authorization_url": "https://meta.example.com/oauth/authorize",
                "token_url": "https://meta.example.com/oauth/token",
            },
        },
    )
    client.app.state.meta_oauth_exchange = _meta_exchange
    start = client.get("/auth/meta", follow_redirects=False)
    state = re.search(r"[?&]state=([^&]+)", start.headers["location"])
    assert state is not None

    callback = client.get(f"/auth/meta/callback?code=fake-code&state={state.group(1)}")
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        email = conn.execute("SELECT email FROM oauth_identities").fetchone()[0]

    assert callback.status_code == 200
    assert email == "meta@example.com"


def test_google_callback_creates_session_and_hub_token_for_memory_access(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    token = _mcp_oauth_token(client)
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        stored_session_hash, stored_csrf_hash = conn.execute(
            "SELECT session_id_hash, csrf_token_hash FROM web_sessions"
        ).fetchone()

    insert = client.post(
        "/memory/save",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "id": "82ceee02-0201-4d1f-9540-64709567f746",
            "source": "connect-ui-test",
            "timestamp": "2026-01-01T00:00:00Z",
            "messages": [{"role": "user", "text": "The connect UI phrase is blue cedar."}],
        },
    )
    search = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": "blue cedar"},
    )

    assert insert.status_code == 200
    assert search.status_code == 200
    assert search.json()["results"]
    assert stored_session_hash.startswith("pbkdf2-sha256:")
    assert stored_csrf_hash.startswith("pbkdf2-sha256:")


def test_google_callback_rejects_browser_without_matching_session_cookie(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    start = client.get("/auth/google", follow_redirects=False)
    state = re.search(r"[?&]state=([^&]+)", start.headers["location"])
    assert state is not None

    browser = TestClient(client.app, base_url="https://memory.example.com")
    callback = browser.get(f"/auth/google/callback?code=fake-code&state={state.group(1)}")
    assert callback.status_code == 400


def test_oauth_authorization_code_flow_issues_mcp_bearer_token(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    redirect_uri = "http://127.0.0.1:49152/oauth/callback"
    verifier = "copilot-local-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
    register = client.post(
        "/oauth/register",
        json={
            "client_name": "Copilot CLI",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
    )
    client_id = register.json()["client_id"]

    authorize = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "state": "copilot-state",
            "scope": "memory:read memory:write",
            "resource": "https://memory.example.com/mcp",
        },
        follow_redirects=False,
    )
    google_state = re.search(r"[?&]state=([^&]+)", authorize.headers["location"])
    assert register.status_code == 201
    assert authorize.status_code == 303
    assert google_state is not None

    browser = TestClient(client.app, base_url="https://memory.example.com")
    browser.cookies.update(client.cookies)
    callback = browser.get(
        f"/auth/google/callback?code=fake-code&state={google_state.group(1)}",
        follow_redirects=False,
    )
    approval = _approve_pending_authorization(browser, callback)
    redirect = urlparse(approval.headers["location"])
    params = parse_qs(redirect.query)
    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": params["code"][0],
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    access_token = token.json()["access_token"]
    search = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"query": "anything"},
    )
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        token_count = conn.execute("SELECT COUNT(*) FROM auth_tokens").fetchone()[0]

    assert approval.status_code == 303
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == redirect_uri
    assert params["state"] == ["copilot-state"]
    assert token.status_code == 200
    assert token.json()["token_type"] == "Bearer"
    assert token.json()["scope"] == "memory:read memory:write"
    assert token_count == 1
    assert search.status_code == 200


def test_oauth_root_aliases_support_codex_no_discovery_fallback(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    redirect_uri = "http://127.0.0.1:45872/callback/crkT507Z-f3e"
    verifier = "codex-fallback-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
    register = client.post(
        "/register",
        json={
            "client_name": "Codex",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
    )
    client_id = register.json()["client_id"]

    authorize = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "state": "codex-state",
            "scope": "memory:read memory:write",
            "resource": "https://memory.example.com/mcp",
        },
        follow_redirects=False,
    )
    google_state = re.search(r"[?&]state=([^&]+)", authorize.headers["location"])
    assert register.status_code == 201
    assert authorize.status_code == 303
    assert google_state is not None

    browser = TestClient(client.app, base_url="https://memory.example.com")
    browser.cookies.update(client.cookies)
    callback = browser.get(
        f"/auth/google/callback?code=fake-code&state={google_state.group(1)}",
        follow_redirects=False,
    )
    approval = _approve_pending_authorization(browser, callback)
    redirect = urlparse(approval.headers["location"])
    params = parse_qs(redirect.query)
    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": params["code"][0],
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    access_token = token.json()["access_token"]
    search = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"query": "anything"},
    )

    assert approval.status_code == 303
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == redirect_uri
    assert params["state"] == ["codex-state"]
    assert token.status_code == 200
    assert token.json()["token_type"] == "Bearer"
    assert token.json()["scope"] == "memory:read memory:write"
    assert search.status_code == 200


def test_oauth_register_rejects_malformed_json(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/oauth/register",
        content="{",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_client_metadata"


@pytest.mark.parametrize(
    "redirect_uri",
    [
        None,
        42,
        {"uri": "http://127.0.0.1/callback"},
        "/oauth/callback",
        "javascript:alert(1)",
        "http://memory.example.com/callback",
        "https://memory.example.com/callback",
        "http://127.0.0.1/callback#fragment",
        " http://127.0.0.1/callback",
        "http://user:pass@127.0.0.1/callback",
        "http://[::1",
    ],
)
def test_oauth_register_rejects_untrusted_redirect_uris(
    tmp_path, monkeypatch, redirect_uri: object
) -> None:
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/oauth/register",
        json={
            "client_name": "Untrusted client",
            "redirect_uris": [redirect_uri],
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_client_metadata"


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "http://localhost/oauth/callback",
        "http://localhost:49152/oauth/callback",
        "http://127.0.0.1:49152/oauth/callback",
        "http://127.1.2.3:49152/oauth/callback",
        "http://[::1]:49152/oauth/callback",
        "https://localhost/oauth/callback",
    ],
)
def test_oauth_register_accepts_loopback_redirect_uris(
    tmp_path, monkeypatch, redirect_uri: str
) -> None:
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/oauth/register",
        json={
            "client_name": "Local MCP client",
            "redirect_uris": [redirect_uri],
        },
    )

    assert response.status_code == 201
    assert response.json()["redirect_uris"] == [redirect_uri]


@pytest.mark.parametrize(
    "payload",
    [
        {"client_name": "x" * 101, "redirect_uris": ["http://127.0.0.1/callback"]},
        {
            "client_name": "too-many-redirects",
            "redirect_uris": [f"http://127.0.0.1:{49000 + index}/callback" for index in range(11)],
        },
        {
            "client_name": "long-redirect",
            "redirect_uris": ["http://127.0.0.1/" + "x" * 2048],
        },
    ],
)
def test_oauth_register_rejects_oversized_metadata(
    tmp_path, monkeypatch, payload: dict[str, object]
) -> None:
    client = _client(tmp_path, monkeypatch)

    response = client.post("/oauth/register", json=payload)

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_client_metadata"


def test_failed_oauth_client_persistence_publishes_no_fallback_client(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)

    async def fail_create(_self: object, **_kwargs: object) -> None:
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(MVPIngestionAgent, "create_oauth_client", fail_create)

    with pytest.raises(RuntimeError, match="storage unavailable"):
        client.post(
            "/oauth/register",
            json={"client_name": "ghost", "redirect_uris": ["http://127.0.0.1/ghost"]},
        )

    assert not hasattr(client.app.state, "oauth_registered_clients")


def test_logged_in_user_mcp_reauth_prompts_google_account_selection(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    login = client.get("/auth/google", follow_redirects=False)
    login_state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
    callback = client.get(f"/auth/google/callback?code=fake-code&state={login_state}")
    redirect_uri = "http://127.0.0.1:49152/oauth/callback"
    verifier = "logged-in-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
    register = client.post(
        "/oauth/register",
        json={
            "client_name": "Local MCP client",
            "redirect_uris": [redirect_uri],
        },
    )

    authorize = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": register.json()["client_id"],
            "redirect_uri": redirect_uri,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "state": "local-client-state",
            "scope": "memory:read memory:write",
            "resource": "https://memory.example.com/mcp",
        },
        follow_redirects=False,
    )
    redirect = urlparse(authorize.headers["location"])
    provider_params = parse_qs(redirect.query)
    provider_callback = client.get(
        f"/auth/google/callback?code=fake-code&state={provider_params['state'][0]}",
        follow_redirects=False,
    )
    approval = _approve_pending_authorization(client, provider_callback)
    callback_redirect = urlparse(approval.headers["location"])
    callback_params = parse_qs(callback_redirect.query)
    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": callback_params["code"][0],
            "redirect_uri": redirect_uri,
            "client_id": register.json()["client_id"],
            "code_verifier": verifier,
        },
    )

    assert login.status_code == 303
    assert callback.status_code == 200
    assert register.status_code == 201
    assert authorize.status_code == 303
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == (
        "https://accounts.google.com/o/oauth2/v2/auth"
    )
    assert provider_params["prompt"] == ["select_account"]
    assert approval.status_code == 303
    assert (
        f"{callback_redirect.scheme}://{callback_redirect.netloc}{callback_redirect.path}"
        == redirect_uri
    )
    assert callback_params["state"] == ["local-client-state"]
    assert callback_params["code"][0].startswith("amh_code_")
    assert token.status_code == 200
    assert token.json()["token_type"] == "Bearer"
    assert token.json()["refresh_token"].startswith("amh_refresh_")


def test_oauth_registered_client_survives_app_restart(tmp_path, monkeypatch) -> None:
    first_client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    redirect_uri = "http://127.0.0.1:49162/oauth/callback"
    register = first_client.post(
        "/oauth/register",
        json={"client_name": "Durable MCP client", "redirect_uris": [redirect_uri]},
    )
    client_id = register.json()["client_id"]

    restarted_client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    login = restarted_client.get("/auth/google", follow_redirects=False)
    login_state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
    callback = restarted_client.get(f"/auth/google/callback?code=fake-code&state={login_state}")
    verifier = "restart-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
    authorize = restarted_client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "state": "restart-state",
            "scope": "memory:read memory:write",
            "resource": "https://memory.example.com/mcp",
        },
        follow_redirects=False,
    )
    redirect = urlparse(authorize.headers["location"])
    provider_params = parse_qs(redirect.query)
    provider_callback = restarted_client.get(
        f"/auth/google/callback?code=fake-code&state={provider_params['state'][0]}",
        follow_redirects=False,
    )
    approval = _approve_pending_authorization(restarted_client, provider_callback)
    callback_redirect = urlparse(approval.headers["location"])
    callback_params = parse_qs(callback_redirect.query)
    token = restarted_client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": callback_params["code"][0],
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )

    assert register.status_code == 201
    assert callback.status_code == 200
    assert authorize.status_code == 303
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == (
        "https://accounts.google.com/o/oauth2/v2/auth"
    )
    assert provider_params["prompt"] == ["select_account"]
    assert approval.status_code == 303
    assert (
        f"{callback_redirect.scheme}://{callback_redirect.netloc}{callback_redirect.path}"
        == redirect_uri
    )
    assert callback_params["state"] == ["restart-state"]
    assert token.status_code == 200
    assert token.json()["refresh_token"].startswith("amh_refresh_")


def test_oauth_authorization_code_can_be_redeemed_by_another_app_instance(
    tmp_path, monkeypatch
) -> None:
    issuer = _client(tmp_path, monkeypatch)
    redeemer = _client(tmp_path, monkeypatch)

    flow = _mcp_oauth_token_response(issuer, state="cross-worker", redeem_client=redeemer)

    assert isinstance(flow["token"], dict)
    assert str(flow["token"]["access_token"])


def test_oauth_provider_state_can_be_consumed_by_another_app_instance(
    tmp_path, monkeypatch
) -> None:
    issuer = _client(tmp_path, monkeypatch)
    redeemer = _client(tmp_path, monkeypatch)
    start = issuer.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    redeemer.cookies.update(issuer.cookies)

    callback = redeemer.get(f"/auth/google/callback?code=fake-code&state={state}")

    assert start.status_code == 303
    assert callback.status_code == 200


def test_oauth_refresh_token_rotates_and_reuse_revokes_family(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    flow = _mcp_oauth_token_response(client, state="refresh-rotate")
    client_id = str(flow["client_id"])
    token = flow["token"]
    assert isinstance(token, dict)
    refresh_token = str(token["refresh_token"])
    refresh = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    rotated = refresh.json()

    replay = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    revoked_access = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {rotated['access_token']}"},
        json={"query": "anything"},
    )

    assert refresh.status_code == 200
    assert rotated["refresh_token"].startswith("amh_refresh_")
    assert rotated["refresh_token"] != refresh_token
    assert rotated["access_token"] != token["access_token"]
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert revoked_access.status_code == 401


def test_concurrent_oauth_refresh_reuse_revokes_winning_credentials(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    flow = _mcp_oauth_token_response(client, state="refresh-race")
    token = flow["token"]
    assert isinstance(token, dict)
    refresh_token = str(token["refresh_token"])
    client_id = str(flow["client_id"])
    barrier = Barrier(2)
    original_consume = MVPIngestionAgent.consume_oauth_refresh_token

    async def coordinated_consume(self, value: str):
        barrier.wait(timeout=10)
        return await original_consume(self, value)

    monkeypatch.setattr(MVPIngestionAgent, "consume_oauth_refresh_token", coordinated_consume)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: client.post("/oauth/token", data=form), range(2)))

    assert sorted(response.status_code for response in responses) == [200, 400]
    winner = next(response.json() for response in responses if response.status_code == 200)
    access = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {winner['access_token']}"},
        json={"query": "anything"},
    )
    assert access.status_code == 401


def test_refresh_persistence_failure_revokes_new_access_token(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    flow = _mcp_oauth_token_response(client, state="refresh-failure")
    token = flow["token"]
    assert isinstance(token, dict)
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        active_before = conn.execute(
            "SELECT COUNT(*) FROM auth_tokens WHERE revoked_at IS NULL"
        ).fetchone()[0]

    async def fail_refresh_persistence(_self: object, **_kwargs: object) -> None:
        raise RuntimeError("injected refresh persistence failure")

    monkeypatch.setattr(MVPIngestionAgent, "create_oauth_refresh_token", fail_refresh_persistence)

    with pytest.raises(RuntimeError, match="injected refresh persistence failure"):
        client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "client_id": flow["client_id"],
            },
        )

    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        active_after = conn.execute(
            "SELECT COUNT(*) FROM auth_tokens WHERE revoked_at IS NULL"
        ).fetchone()[0]
    assert active_after == active_before


def test_oauth_revoke_refresh_token_revokes_family_and_access_token(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    flow = _mcp_oauth_token_response(client, state="refresh-revoke")
    client_id = str(flow["client_id"])
    token = flow["token"]
    assert isinstance(token, dict)
    refresh_token = str(token["refresh_token"])
    access_token = str(token["access_token"])

    revoke = client.post("/oauth/revoke", data={"token": refresh_token})
    refresh = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    access = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"query": "anything"},
    )

    assert revoke.status_code == 200
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"
    assert access.status_code == 401


def test_oauth_revoke_access_token_revokes_hub_token(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    flow = _mcp_oauth_token_response(client, state="access-revoke")
    client_id = str(flow["client_id"])
    token = flow["token"]
    assert isinstance(token, dict)
    access_token = str(token["access_token"])
    refresh_token = str(token["refresh_token"])

    revoke = client.post("/oauth/revoke", data={"token": access_token})
    refresh = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    access = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"query": "anything"},
    )

    assert revoke.status_code == 200
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"
    assert access.status_code == 401


def test_oauth_authorize_approve_rejects_missing_csrf(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    login = client.get("/auth/google", follow_redirects=False)
    login_state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
    callback = client.get(f"/auth/google/callback?code=fake-code&state={login_state}")
    register = client.post(
        "/oauth/register",
        json={"client_name": "Local MCP client", "redirect_uris": ["http://127.0.0.1/cb"]},
    )
    authorize = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": register.json()["client_id"],
            "redirect_uri": "http://127.0.0.1/cb",
            "code_challenge": _pkce_challenge(
                "csrf-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
            ),
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )

    approve = client.post("/oauth/authorize/approve", data={}, follow_redirects=False)

    assert callback.status_code == 200
    assert authorize.status_code == 303
    assert approve.status_code == 403


@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"scope": "memory:read memory:admin"}, "invalid_scope"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"code_challenge": "a" * 42 + "="}, "invalid_request"),
    ],
)
def test_oauth_authorization_errors_redirect_after_uri_validation(
    tmp_path, monkeypatch, overrides: dict[str, str], expected_error: str
) -> None:
    client = _client(tmp_path, monkeypatch)
    redirect_uri = "http://127.0.0.1:49170/oauth/callback"
    register = client.post(
        "/oauth/register",
        json={"client_name": "Validation client", "redirect_uris": [redirect_uri]},
    )
    params = {
        "response_type": "code",
        "client_id": register.json()["client_id"],
        "redirect_uri": redirect_uri,
        "code_challenge": _pkce_challenge(
            "validation-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
        ),
        "code_challenge_method": "S256",
        "scope": "memory:read memory:write",
        "state": "unchanged-state",
    }
    params.update(overrides)

    response = client.get("/oauth/authorize", params=params, follow_redirects=False)
    error_params = parse_qs(urlparse(response.headers["location"]).query)

    assert response.status_code == 303
    assert error_params["error"] == [expected_error]
    assert error_params["state"] == ["unchanged-state"]


def test_oauth_authorization_deny_returns_access_denied_and_state(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    redirect_uri = "http://127.0.0.1:49171/oauth/callback"
    verifier = "deny-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
    register = client.post(
        "/oauth/register",
        json={"client_name": "Denied client", "redirect_uris": [redirect_uri]},
    )
    authorize = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": register.json()["client_id"],
            "redirect_uri": redirect_uri,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "scope": "memory:read",
            "state": "denial-state",
        },
        follow_redirects=False,
    )
    provider_state = parse_qs(urlparse(authorize.headers["location"]).query)["state"][0]
    callback = client.get(
        f"/auth/google/callback?code=fake-code&state={provider_state}",
        follow_redirects=False,
    )
    consent = client.get(callback.headers["location"])
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', consent.text)
    assert csrf is not None

    denial = client.post(
        "/oauth/authorize/deny",
        data={"csrf_token": csrf.group(1)},
        follow_redirects=False,
    )
    denial_params = parse_qs(urlparse(denial.headers["location"]).query)

    assert denial.status_code == 303
    assert denial_params["error"] == ["access_denied"]
    assert denial_params["state"] == ["denial-state"]
    assert not getattr(client.app.state, "oauth_authorization_codes", {})


def test_oauth_token_error_uses_top_level_shape_and_no_store_headers(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)

    response = client.post("/oauth/token", data={"grant_type": "invalid"})

    assert response.status_code == 400
    assert response.json()["error"] == "unsupported_grant_type"
    assert "detail" not in response.json()
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"


def test_oauth_token_rejects_non_ascii_pkce_verifier_as_invalid_grant(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    client.app.state.oauth_authorization_codes = {
        "amh_code_non_ascii": {
            "client_id": "amh_client_test",
            "redirect_uri": "http://127.0.0.1:49152/oauth/callback",
            "code_challenge": _pkce_challenge(
                "valid-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
            ),
            "owner_id": "owner-a",
            "expires_at": int(time.time()) + 300,
            "resource": "https://memory.example.com/mcp",
        }
    }

    response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": "amh_code_non_ascii",
            "redirect_uri": "http://127.0.0.1:49152/oauth/callback",
            "client_id": "amh_client_test",
            "code_verifier": "invalid-pkce-verifier-éabcdefghijklmnopqrstuvwxyz0123456789",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_google_callback_rejects_invalid_state_and_denied_domain(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.org"])
    start = client.get("/auth/google", follow_redirects=False)
    state = re.search(r"[?&]state=([^&]+)", start.headers["location"])
    assert state is not None

    invalid_state = client.get("/auth/google/callback?code=fake-code&state=wrong")
    denied_domain = client.get(f"/auth/google/callback?code=fake-code&state={state.group(1)}")

    assert invalid_state.status_code == 400
    assert denied_domain.status_code == 403


def test_google_callback_rejects_wrong_audience_and_expired_token(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)

    async def wrong_audience(**kwargs):
        claims = await _google_exchange(**kwargs)
        claims["aud"] = "other-client-id"
        return claims

    async def expired(**kwargs):
        claims = await _google_exchange(**kwargs)
        claims["exp"] = int(time.time()) - 1
        return claims

    client.app.state.google_oauth_exchange = wrong_audience
    wrong_start = client.get("/auth/google", follow_redirects=False)
    wrong_state = re.search(r"[?&]state=([^&]+)", wrong_start.headers["location"])
    assert wrong_state is not None
    wrong_response = client.get(
        f"/auth/google/callback?code=fake-code&state={wrong_state.group(1)}"
    )

    client.app.state.google_oauth_exchange = expired
    expired_start = client.get("/auth/google", follow_redirects=False)
    expired_state = re.search(r"[?&]state=([^&]+)", expired_start.headers["location"])
    assert expired_state is not None
    expired_response = client.get(
        f"/auth/google/callback?code=fake-code&state={expired_state.group(1)}"
    )

    assert wrong_response.status_code == 403
    assert expired_response.status_code == 403


def test_google_callback_verifies_signed_id_token_and_matching_nonce(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    _disable_google_exchange_override(client)
    key = RSAKey.generate_key(2048, parameters={"kid": "google-key-a", "alg": "RS256"})
    start = client.get("/auth/google", follow_redirects=False)
    redirect = urlparse(start.headers["location"])
    params = parse_qs(redirect.query)
    id_token = _signed_google_id_token(key, nonce=params["nonce"][0])
    _install_oidc_httpx(
        monkeypatch,
        id_token=id_token,
        jwks={"keys": [key.as_dict(private=False)]},
    )

    callback = client.get(f"/auth/google/callback?code=fake-code&state={params['state'][0]}")

    assert start.status_code == 303
    assert callback.status_code == 200


def test_google_login_uses_provider_pkce_s256_and_token_verifier(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    _disable_google_exchange_override(client)
    key = RSAKey.generate_key(2048, parameters={"kid": "google-key-a", "alg": "RS256"})
    start = client.get("/auth/google", follow_redirects=False)
    params = parse_qs(urlparse(start.headers["location"]).query)
    id_token = _signed_google_id_token(key, nonce=params["nonce"][0])
    _install_oidc_httpx(
        monkeypatch,
        id_token=id_token,
        jwks={"keys": [key.as_dict(private=False)]},
    )

    callback = client.get(f"/auth/google/callback?code=fake-code&state={params['state'][0]}")
    token_request = _OAuthHTTPClient.token_requests[0]
    code_verifier = str(token_request["code_verifier"])

    assert start.status_code == 303
    assert callback.status_code == 200
    assert params["code_challenge_method"] == ["S256"]
    assert params["code_challenge"] == [_pkce_challenge(code_verifier)]
    assert code_verifier not in start.headers["location"]
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        active_states = conn.execute(
            "SELECT COUNT(*) FROM oauth_provider_states WHERE consumed_at IS NULL"
        ).fetchone()[0]
    assert active_states == 0


def test_google_callback_rejects_unsigned_id_token(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    _disable_google_exchange_override(client)
    key = RSAKey.generate_key(2048, parameters={"kid": "google-key-a", "alg": "RS256"})
    start = client.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    _install_oidc_httpx(
        monkeypatch,
        id_token="not-a-signed-token",
        jwks={"keys": [key.as_dict(private=False)]},
    )

    response = client.get(f"/auth/google/callback?code=fake-code&state={state}")

    assert response.status_code == 403


def test_google_callback_rejects_wrong_nonce_and_replayed_state(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    _disable_google_exchange_override(client)
    key = RSAKey.generate_key(2048, parameters={"kid": "google-key-a", "alg": "RS256"})
    start = client.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    id_token = _signed_google_id_token(key, nonce="attacker-nonce")
    _install_oidc_httpx(
        monkeypatch,
        id_token=id_token,
        jwks={"keys": [key.as_dict(private=False)]},
    )

    wrong_nonce = client.get(f"/auth/google/callback?code=fake-code&state={state}")
    replay = client.get(f"/auth/google/callback?code=fake-code&state={state}")

    assert wrong_nonce.status_code == 403
    assert replay.status_code == 400


def test_google_callback_rejects_expired_state(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    start = client.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        conn.execute(
            "UPDATE oauth_provider_states SET expires_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )

    response = client.get(f"/auth/google/callback?code=fake-code&state={state}")

    assert response.status_code == 400


def test_google_oauth_state_quota_is_per_browser(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)

    for _ in range(8):
        response = client.get("/auth/google", follow_redirects=False)
        assert response.status_code == 303

    rejected = client.get("/auth/google", follow_redirects=False)
    other_browser = TestClient(client.app, base_url="https://memory.example.com")
    independent = other_browser.get("/auth/google", follow_redirects=False)

    assert rejected.status_code == 429
    assert independent.status_code == 303


def test_oauth_registered_client_quota_is_enforced_in_durable_storage(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    for index in range(128):
        response = client.post(
            "/oauth/register",
            json={
                "client_name": f"client-{index}",
                "redirect_uris": [f"http://127.0.0.1:{49152 + index}/callback"],
            },
        )
        assert response.status_code == 201

    rejected = client.post(
        "/oauth/register",
        json={"client_name": "overflow", "redirect_uris": ["http://127.0.0.1/overflow"]},
    )
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        durable_count = conn.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0]

    assert rejected.status_code == 400
    assert rejected.json()["detail"]["error"] == "invalid_client_metadata"
    assert durable_count == 128


@pytest.mark.parametrize(
    ("field", "wrong_value"),
    [
        ("client_id", "wrong-client"),
        ("redirect_uri", "http://127.0.0.1:49152/wrong"),
        ("code_verifier", "wrong-verifier-abcdefghijklmnopqrstuvwxyz0123456789"),
        ("code_verifier", "malformed"),
    ],
)
def test_oauth_authorization_code_binding_mismatch_does_not_consume_code(
    tmp_path, monkeypatch, field: str, wrong_value: str
) -> None:
    client = _client(tmp_path, monkeypatch, allowed_domains=["example.com"])
    authorization = _mcp_oauth_authorization_code(client, state=f"mismatch-{field}")
    correct_form = {
        "grant_type": "authorization_code",
        "code": authorization["code"],
        "redirect_uri": authorization["redirect_uri"],
        "client_id": authorization["client_id"],
        "code_verifier": authorization["verifier"],
    }
    wrong_form = dict(correct_form)
    wrong_form[field] = wrong_value

    rejected = client.post("/oauth/token", data=wrong_form)
    accepted = client.post("/oauth/token", data=correct_form)

    assert rejected.status_code == 400
    assert rejected.json()["error"] == "invalid_grant"
    assert accepted.status_code == 200


def test_oauth_authorization_code_is_single_use(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    redirect_uri = "http://127.0.0.1:49153/oauth/callback"
    verifier = "single-use-pkce-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
    register = client.post(
        "/oauth/register",
        json={
            "client_name": "Test MCP client",
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
    )
    client_id = register.json()["client_id"]
    authorize = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "state": "single-use-state",
            "scope": "memory:read memory:write",
            "resource": "https://memory.example.com/mcp",
        },
        follow_redirects=False,
    )
    google_state = re.search(r"[?&]state=([^&]+)", authorize.headers["location"])
    assert google_state is not None
    browser = TestClient(client.app, base_url="https://memory.example.com")
    browser.cookies.update(client.cookies)
    callback = browser.get(
        f"/auth/google/callback?code=fake-code&state={google_state.group(1)}",
        follow_redirects=False,
    )
    approval = _approve_pending_authorization(browser, callback)
    code = parse_qs(urlparse(approval.headers["location"]).query)["code"][0]
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    first = client.post("/oauth/token", data=form)
    second = client.post("/oauth/token", data=form)

    assert first.status_code == 200
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_grant"


def test_reauth_with_different_google_account_isolates_memory(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    owner_a_token = _mcp_oauth_token(client, state="owner-a")
    insert = client.post(
        "/memory/save",
        headers={"Authorization": f"Bearer {owner_a_token}"},
        json={
            "id": "dc8508da-8875-47bd-a693-42f9f9a5620c",
            "source": "connect-ui-test",
            "timestamp": "2026-01-01T00:00:00Z",
            "messages": [{"role": "user", "text": "Alice-only recall phrase is silver pine."}],
        },
    )
    assert insert.status_code == 200

    client.app.state.google_oauth_exchange = _google_exchange_b
    owner_b_token = _mcp_oauth_token(client, state="owner-b")
    owner_b_search = client.post(
        "/operator/memory/search",
        headers={"Authorization": f"Bearer {owner_b_token}"},
        json={"query": "silver pine"},
    )

    assert owner_b_search.status_code == 200
    assert owner_b_search.json()["results"] == []


def test_google_subjects_map_to_stable_distinct_users(tmp_path, monkeypatch) -> None:
    store = SQLiteMetadataStore(tmp_path / "metadata.sqlite3")
    alice = store.find_or_create_oauth_identity(
        provider="google",
        provider_subject="google-subject-a",
        username="alice",
        email="Alice@Example.com",
        display_name="Alice",
    )
    alice_again = store.find_or_create_oauth_identity(
        provider="google",
        provider_subject="google-subject-a",
        username="alice-updated",
        email="alice@example.com",
        display_name="Alice Updated",
    )
    bob = store.find_or_create_oauth_identity(
        provider="google",
        provider_subject="google-subject-b",
        email="bob@example.com",
        display_name="Bob",
    )

    assert alice["user_id"] == alice_again["user_id"]
    assert alice["user_id"] != bob["user_id"]
    assert alice_again["email"] == "alice@example.com"
    assert alice_again["username"] == "alice-updated"
