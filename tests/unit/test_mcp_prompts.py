from __future__ import annotations

import json

from fastapi.testclient import TestClient

from memory.api.server import create_app
from tests.mcp_protocol import initialize_mcp_session


def _event_data_json(event_stream_body: str) -> dict[str, object]:
    for line in event_stream_body.splitlines():
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    raise AssertionError("No event-stream data payload found")


def _mcp_client() -> TestClient:
    app = create_app(config={"interfaces": {"mcp": True, "api": False}})
    return TestClient(app)


def test_mcp_prompts_are_not_advertised() -> None:
    with _mcp_client() as client:
        headers = initialize_mcp_session(client)
        list_response = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "prompts/list", "params": {}},
            headers=headers,
        )
        assert list_response.status_code == 200
        list_result = _event_data_json(list_response.text)["result"]
        assert isinstance(list_result, dict)
        prompts = list_result.get("prompts")
        assert isinstance(prompts, list)
        assert prompts == []
