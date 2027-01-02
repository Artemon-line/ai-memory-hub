from __future__ import annotations

import copy
import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest
from fastapi.testclient import TestClient

from memory.api.server import create_app

OLLAMA_BASE_URL = os.getenv("AMH_OLLAMA_BASE_URL", "http://localhost:11434")
HTTP_EMBEDDING_BASE_URL = f"{OLLAMA_BASE_URL.rstrip('/')}/v1"
CHAT_MODEL = os.getenv("AMH_OLLAMA_CHAT_MODEL", "qwen2.5:0.5b")


CLIENT_PROFILES: list[dict[str, Any]] = [
    {
        "name": "codex",
        "version": "smoke",
        "payload": {
            "source": "codex-cli",
            "conversation": [
                {
                    "role": "user",
                    "content": "Codex smoke memory: pytest should use MCP tools.",
                },
                {
                    "role": "assistant",
                    "content": "Codex smoke response: MCP insert and search are working.",
                },
            ],
            "metadata": {"saved_at": "2026-06-06T00:00:00Z"},
            "tags": ["codex", "smoke"],
        },
        "query": "Codex pytest MCP",
        "expected": {
            "source": "codex-cli",
            "metadata": {"saved_at": "2026-06-06T00:00:00Z"},
            "tags": ["codex", "smoke"],
            "first_text": "Codex smoke memory: pytest should use MCP tools.",
        },
    },
    {
        "name": "gemini-cli",
        "version": "smoke",
        "payload": {
            "source": "gemini",
            "messages": [
                {
                    "role": "user",
                    "content": "Gemini smoke memory: compare vector retrieval.",
                },
                {
                    "role": "assistant",
                    "content": "Gemini smoke response: retrieval cites the stored turn.",
                },
            ],
            "metadata": {"model": "gemini-smoke"},
        },
        "query": "Gemini vector retrieval",
        "expected": {
            "source": "gemini",
            "metadata": {"model": "gemini-smoke"},
            "tags": [],
            "first_text": "Gemini smoke memory: compare vector retrieval.",
        },
    },
    {
        "name": "vscode-copilot",
        "version": "smoke",
        "payload": {
            "source": "vscode-copilot",
            "messages": [
                {
                    "role": "user",
                    "text": "VS Code Copilot smoke memory: workspace tests run in CI.",
                },
                {
                    "role": "assistant",
                    "text": "VS Code Copilot smoke response: client metadata is preserved.",
                },
            ],
            "metadata": {"workspace": "ai-memory-hub"},
            "tags": ["copilot", "vscode", "smoke"],
        },
        "query": "Copilot workspace CI",
        "expected": {
            "source": "vscode-copilot",
            "metadata": {"workspace": "ai-memory-hub"},
            "tags": ["copilot", "vscode", "smoke"],
            "first_text": "VS Code Copilot smoke memory: workspace tests run in CI.",
        },
    },
    {
        "name": "claude-code",
        "version": "smoke",
        "payload": {
            "source": "claude-code",
            "messages": [
                {
                    "role": "user",
                    "content": "Claude smoke memory: verify Anthropic-style client context.",
                },
                {
                    "role": "assistant",
                    "content": "Claude smoke response: ai-memory-hub stores normalized messages.",
                },
            ],
            "metadata": {
                "provider": "anthropic",
                "model": "claude-smoke",
                "session_id": "claude-smoke-session",
            },
            "tags": ["claude", "smoke"],
        },
        "query": "Claude Anthropic normalized messages",
        "expected": {
            "source": "claude-code",
            "metadata": {
                "provider": "anthropic",
                "model": "claude-smoke",
                "session_id": "claude-smoke-session",
            },
            "tags": ["claude", "smoke"],
            "first_text": "Claude smoke memory: verify Anthropic-style client context.",
        },
    },
    {
        "name": "opencode",
        "version": "smoke",
        "payload": {
            "source": "opencode",
            "messages": [
                {
                    "role": "user",
                    "content": "opencode smoke memory: store local coding-agent context.",
                },
                {
                    "role": "assistant",
                    "content": "opencode smoke response: memory_ask returns citations.",
                },
            ],
            "metadata": {"provider": "ollama", "model": "opencode-smoke"},
        },
        "query": "opencode coding-agent citations",
        "expected": {
            "source": "opencode",
            "metadata": {"provider": "ollama", "model": "opencode-smoke"},
            "tags": [],
            "first_text": "opencode smoke memory: store local coding-agent context.",
        },
    },
]

MALFORMED_PAYLOAD_CASES: list[dict[str, Any]] = [
    {
        "name": "non-object-conversation-json",
        "arguments": {"conversation_json": "not an object"},
        "expected_message": "conversation_json",
    },
    {
        "name": "missing-messages",
        "arguments": {
            "conversation_json": {
                "source": "codex-cli",
                "metadata": {"imported_at": "2026-06-06T00:00:00Z"},
            }
        },
        "expected_message": "messages",
    },
    {
        "name": "messages-not-array",
        "arguments": {
            "conversation_json": {
                "source": "gemini",
                "messages": "bad messages",
                "metadata": {"imported_at": "2026-06-06T00:00:00Z"},
            }
        },
        "expected_message": "messages",
    },
    {
        "name": "invalid-role",
        "arguments": {
            "conversation_json": {
                "source": "vscode-copilot",
                "messages": [{"role": "tool", "text": "unsupported role"}],
                "metadata": {"imported_at": "2026-06-06T00:00:00Z"},
            }
        },
        "expected_message": "role",
    },
    {
        "name": "empty-messages",
        "arguments": {
            "conversation_json": {
                "source": "claude-code",
                "messages": [],
                "metadata": {"imported_at": "2026-06-06T00:00:00Z"},
            }
        },
        "expected_message": "messages",
    },
    {
        "name": "invalid-explicit-id",
        "arguments": {
            "conversation_json": {
                "id": "not-a-uuid",
                "source": "opencode",
                "messages": [{"role": "user", "text": "bad id"}],
                "metadata": {"imported_at": "2026-06-06T00:00:00Z"},
            }
        },
        "expected_message": "id must be a valid UUID",
    },
]


def _require_ollama() -> None:
    try:
        with urlopen(OLLAMA_BASE_URL, timeout=2) as response:
            if response.status >= 400:
                pytest.skip(f"Ollama returned HTTP {response.status}")
    except (OSError, URLError) as exc:
        pytest.skip(f"Ollama is not reachable at {OLLAMA_BASE_URL}: {exc}")


def _event_data_json(event_stream_body: str) -> dict[str, Any]:
    for line in event_stream_body.splitlines():
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    raise AssertionError(f"No event-stream data payload found: {event_stream_body}")


def _event_result_json(event_stream_body: str) -> dict[str, Any]:
    for line in event_stream_body.splitlines():
        if not line.startswith("data: "):
            continue
        payload = json.loads(line.removeprefix("data: "))
        if "result" in payload:
            return payload
    raise AssertionError(f"No event-stream result payload found: {event_stream_body}")


def _tool_payload(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    result = _event_result_json(response.text)["result"]
    content = result["content"]
    assert isinstance(content, list) and content
    text = content[0]["text"]
    assert isinstance(text, str)
    return json.loads(text)


def _mcp_client(tmp_path: Any) -> TestClient:
    app = create_app(
        config={
            "interfaces": {"mcp": True, "api": False},
            "embedding_endpoint": {"base_url": HTTP_EMBEDDING_BASE_URL, "api_key": "ollama"},
            "paths": {"data_dir": str(tmp_path)},
            "providers": {
                "embeddings": "http",
                "embedding_model": "nomic-embed-text",
                "embedding_dimension": 768,
                "metadata_db": "sqlite",
                "vector_db": "memory",
            },
        }
    )
    return TestClient(app)


def _initialize(client: TestClient, profile: dict[str, Any]) -> dict[str, str]:
    headers = {"Accept": "application/json, text/event-stream"}
    response = client.post(
        "/mcp/",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {
                    "name": profile["name"],
                    "version": profile["version"],
                },
            },
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    session_id = response.headers.get("mcp-session-id")
    assert session_id
    return {**headers, "Mcp-Session-Id": session_id}


def _call_tool(
    client: TestClient,
    headers: dict[str, str],
    *,
    request_id: int,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    response = client.post(
        "/mcp/",
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=headers,
    )
    return _tool_payload(response)


def _fresh_payload(profile: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(profile["payload"])


def _assert_public_memory_shape(memory: dict[str, Any], profile: dict[str, Any]) -> None:
    expected = profile["expected"]
    assert memory["source"] == expected["source"]
    assert memory["messages"][0]["text"] == expected["first_text"]
    assert "hash" not in memory["messages"][0]

    metadata = memory["metadata"]
    assert "conversation_hash" not in metadata
    assert "message_hashes" not in metadata
    for key, value in expected["metadata"].items():
        assert metadata[key] == value
    if expected["tags"]:
        assert metadata["tags"] == expected["tags"]


@pytest.mark.parametrize(
    "profile",
    CLIENT_PROFILES,
    ids=[profile["name"] for profile in CLIENT_PROFILES],
)
def test_mcp_client_profile_smoke_with_ollama_embeddings(
    profile: dict[str, Any], tmp_path: Any
) -> None:
    _require_ollama()

    with _mcp_client(tmp_path / profile["name"]) as client:
        headers = _initialize(client, profile)

        saved = _call_tool(
            client,
            headers,
            request_id=2,
            name="memory_save",
            arguments={"conversation_json": _fresh_payload(profile)},
        )
        assert saved["status"] == "ok"
        assert isinstance(saved["id"], str)
        assert saved["outcome"] == "created"
        assert saved["review_state"] == "active"

        detailed_ask = _call_tool(
            client,
            headers,
            request_id=3,
            name="memory_ask",
            arguments={
                "question": profile["query"],
                "top_k": 5,
                "response_format": "detailed",
            },
        )
        assert detailed_ask["status"] == "ok"
        assert detailed_ask["answer"]
        assert saved["id"] in {
            citation.get("id") or citation.get("conversation_id")
            for citation in detailed_ask["citations"]
        }
        stored_row = next(
            row for row in detailed_ask["results"] if row["id"] == saved["id"]
        )
        _assert_public_memory_shape(stored_row["conversation"], profile)

        ask = _call_tool(
            client,
            headers,
            request_id=4,
            name="memory_ask",
            arguments={"question": profile["query"], "top_k": 5},
        )
        assert ask["status"] == "ok"
        assert ask["error_code"] is None
        assert ask["error_message"] is None
        assert ask["answer"]
        assert "results" not in ask
        assert ask["memory_result_count"] >= 1
        assert ask["citation_count"] >= 1
        assert "citations" not in ask
        assert "evidence" not in ask
        assert "structured_evidence" not in ask
        assert "provenance" not in ask
        assert "hash" not in json.dumps(ask)


@pytest.mark.parametrize(
    "case",
    MALFORMED_PAYLOAD_CASES,
    ids=[case["name"] for case in MALFORMED_PAYLOAD_CASES],
)
def test_mcp_client_malformed_payloads_return_invalid_input_envelope(
    case: dict[str, Any], tmp_path: Any
) -> None:
    profile = {"name": f"negative-{case['name']}", "version": "smoke"}
    with _mcp_client(tmp_path / case["name"]) as client:
        headers = _initialize(client, profile)
        result = _call_tool(
            client,
            headers,
            request_id=2,
            name="memory_save",
            arguments=copy.deepcopy(case["arguments"]),
        )

        assert result["status"] == "error"
        assert result["error_code"] == "invalid_input"
        assert case["expected_message"] in result["error_message"]
        assert result["id"] is None
        assert result["results"] == []
        assert result["cursor"] is None


def test_ollama_chat_completion_smoke() -> None:
    _require_ollama()
    request = Request(
        f"{HTTP_EMBEDDING_BASE_URL}/chat/completions",
        data=json.dumps(
            {
                "model": CHAT_MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a smoke-test responder.",
                    },
                    {
                        "role": "user",
                        "content": "Reply briefly to confirm chat completion is available.",
                    }
                ],
                "max_tokens": 64,
                "temperature": 0,
            }
        ).encode("utf-8"),
        headers={
            "Authorization": "Bearer ollama",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=120) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            detail = exc.read().decode("utf-8", errors="replace")
            pytest.skip(f"Ollama chat model is not available locally: {detail}")
        raise
    except URLError as exc:
        pytest.skip(f"Ollama chat model is not available locally: {exc}")

    choices = payload.get("choices") if isinstance(payload, dict) else None
    assert isinstance(choices, list) and choices
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    assert isinstance(message, dict)
    content = message.get("content")
    assert isinstance(content, str)
    finish_reason = choices[0].get("finish_reason") if isinstance(choices[0], dict) else None
    assert content.strip() or finish_reason in {"stop", "length"}
