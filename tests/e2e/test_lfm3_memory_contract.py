from __future__ import annotations

import json
import os
import sys
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

OLLAMA_BASE_URL = os.getenv("AMH_OLLAMA_BASE_URL", "http://localhost:11434")
LFM3_MODEL = os.getenv(
    "AMH_LFM3_MODEL",
    "lfm3:1.7b-q4_K_M",
)
ARTIFACT_DIR = Path(os.getenv("AMH_LFM3_ARTIFACT_DIR", "artifacts/lfm3-e2e"))


def _text_content(result: Any) -> str:
    for item in result.content:
        if isinstance(item, TextContent):
            return item.text
    raise AssertionError(f"MCP result did not contain text: {result}")


def _json_content(result: Any) -> dict[str, Any]:
    return json.loads(_text_content(result))


def _tool_schemas(tools: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": tool.input_schema,
            },
        }
        for tool in tools
    ]


def _chat_with_tools(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
    payload = {
        "model": LFM3_MODEL,
        "messages": messages,
        "tools": tools,
        "stream": False,
        "options": {"temperature": 0, "seed": 0},
    }
    request = Request(
        f"{OLLAMA_BASE_URL.rstrip('/')}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=180) as response:
        return json.loads(response.read())


def _tool_calls(response: dict[str, Any]) -> list[dict[str, Any]]:
    message = response.get("message", {})
    calls = message.get("tool_calls", [])
    return calls if isinstance(calls, list) else []


def _arguments(call: dict[str, Any]) -> dict[str, Any]:
    function = call.get("function", {})
    arguments = function.get("arguments", {})
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise AssertionError(f"Tool arguments were not an object: {arguments!r}")
    return arguments


def _write_failure_artifact(
    *, prompt: str, schemas: list[dict[str, Any]], calls: list[dict[str, Any]], response: Any
) -> None:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    (ARTIFACT_DIR / "failure.json").write_text(
        json.dumps(
            {
                "prompt": prompt,
                "model": LFM3_MODEL,
                "decoding": {"temperature": 0, "seed": 0},
                "advertised_tools": [schema["function"]["name"] for schema in schemas],
                "tool_calls": calls,
                "bounded_response": str(response)[:8000],
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _conversation(*, source: str, timestamp: str, marker: str) -> dict[str, Any]:
    return {
        "source": source,
        "timestamp": timestamp,
        "metadata": {"save_intent": "explicit_user_request"},
        "messages": [{"role": "user", "text": marker}],
    }


async def _call_model_once(
    session: ClientSession,
    *,
    prompt: str,
    schemas: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    response = _chat_with_tools(
        [
            {
                "role": "system",
                "content": (
                    "You have exactly two memory tools. Use memory_ask exactly once for this "
                    "request. Never retry, broaden scope, or call another tool."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        schemas,
    )
    calls = _tool_calls(response)
    assert len(calls) == 1, f"Expected exactly one tool call, got {calls!r}"
    call = calls[0]
    assert call.get("function", {}).get("name") == "memory_ask"
    arguments = _arguments(call)
    assert str(arguments.get("question", "")).strip()
    result = await session.call_tool("memory_ask", arguments)
    assert not getattr(result, "is_error", False), result
    return response, _json_content(result), calls


async def _call_save_model_once(
    session: ClientSession,
    *,
    prompt: str,
    schemas: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    save_schema = [
        schema
        for schema in schemas
        if schema.get("function", {}).get("name") == "memory_save"
    ]
    assert len(save_schema) == 1, "memory_save schema was not advertised"
    response = _chat_with_tools(
        [
            {
                "role": "system",
                "content": (
                    "Use memory_save exactly once for this request. Put one complete "
                    "conversation object in conversation_json and do not call another tool."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        save_schema,
    )
    calls = _tool_calls(response)
    assert len(calls) == 1, f"Expected exactly one save tool call, got {calls!r}"
    call = calls[0]
    assert call.get("function", {}).get("name") == "memory_save"
    arguments = _arguments(call)
    conversation = arguments.get("conversation_json")
    assert isinstance(conversation, dict)
    saved = await session.call_tool("memory_save", arguments)
    assert not getattr(saved, "is_error", False), saved
    assert _json_content(saved)["status"] == "ok"
    return response, calls


@pytest.mark.asyncio
async def test_lfm3_uses_the_two_operation_memory_contract() -> None:
    if os.getenv("AMH_RUN_LFM3_E2E") != "1":
        pytest.skip("Set AMH_RUN_LFM3_E2E=1 to run the LFM3 contract lane")

    now = datetime.now(UTC)
    month = now.month - 3
    year = now.year
    if month <= 0:
        month += 12
        year -= 1
    in_range = f"{year:04d}-{month:02d}-15T10:00:00Z"
    out_of_range = f"{year:04d}-{month - 1 or 12:02d}-15T10:00:00Z"

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).parent / "mcp_server_entry.py")],
    )
    async with AsyncExitStack() as stack:
        read, write = await stack.enter_async_context(stdio_client(server_params))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        listed = await session.list_tools()
        assert {tool.name for tool in listed.tools} == {"memory_save", "memory_ask"}
        schemas = _tool_schemas(listed.tools)

        for conversation in (
            _conversation(
                source="deepseek",
                timestamp=now.isoformat().replace("+00:00", "Z"),
                marker="DeepSeek GPU marker: choose the fictional Asterion X2 accelerator.",
            ),
            _conversation(
                source="hermes",
                timestamp=in_range,
                marker="Hermes in-range marker: should I use the cedar release train?",
            ),
            _conversation(
                source="hermes",
                timestamp=out_of_range,
                marker="Hermes out-of-range marker: this must not be returned.",
            ),
            _conversation(
                source="codex",
                timestamp=in_range,
                marker="Distractor Hermes GPU marker from another source.",
            ),
        ):
            saved = await session.call_tool("memory_save", {"conversation_json": conversation})
            assert not getattr(saved, "is_error", False), saved
            assert _json_content(saved)["status"] == "ok"

        for prompt, expected in (
            (
                "What GPU did I discuss with DeepSeek?",
                "DeepSeek GPU marker: choose the fictional Asterion X2 accelerator.",
            ),
            (
                "What was I asking Hermes three months ago?",
                "Hermes in-range marker: should I use the cedar release train?",
            ),
        ):
            try:
                _, result, calls = await _call_model_once(
                    session, prompt=prompt, schemas=schemas
                )
                assert result.get("citation_count", 0) >= 1
                assert expected in json.dumps(result)
                if "Hermes" in prompt:
                    assert "out-of-range marker" not in json.dumps(result)
                    assert "Distractor Hermes" not in json.dumps(result)
            except (AssertionError, URLError, TimeoutError, json.JSONDecodeError) as exc:
                _write_failure_artifact(
                    prompt=prompt,
                    schemas=schemas,
                    calls=locals().get("calls", []),
                    response=str(exc),
                )
                raise

        save_prompt = (
            "Save this memory exactly once. Call memory_save with conversation_json set to "
            "this complete object: source=manual, timestamp=2026-12-28T12:00:00Z, "
            "metadata.save_intent=explicit_user_request, and messages containing one "
            "user message with text cobalt-sunrise-42. Do not omit metadata or messages."
        )
        try:
            _, save_calls = await _call_save_model_once(
                session, prompt=save_prompt, schemas=schemas
            )
            _, save_result, ask_calls = await _call_model_once(
                session,
                prompt=(
                    "Which memory contains the exact marker cobalt-sunrise-42? "
                    "Ask memory using that exact marker and return the matching result."
                ),
                schemas=schemas,
            )
            assert save_calls[0]["function"]["name"] == "memory_save"
            assert len(ask_calls) == 1
            assert "cobalt-sunrise-42" in json.dumps(save_result)
        except (AssertionError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            _write_failure_artifact(
                prompt=save_prompt,
                schemas=schemas,
                calls=locals().get("save_calls", []),
                response=str(exc),
            )
            raise
