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


def test_mcp_resources_are_not_advertised() -> None:
    with _mcp_client() as client:
        headers = initialize_mcp_session(client)
        list_response = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}},
            headers=headers,
        )
        assert list_response.status_code == 200
        list_result = _event_data_json(list_response.text)["result"]
        assert isinstance(list_result, dict)
        resources = list_result.get("resources")
        assert isinstance(resources, list)
        assert resources == []


def test_mcp_resource_templates_are_not_advertised() -> None:
    with _mcp_client() as client:
        headers = initialize_mcp_session(client)
        templates_response = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/templates/list",
                "params": {},
            },
            headers=headers,
        )
        assert templates_response.status_code == 200
        result = _event_data_json(templates_response.text)["result"]
        assert isinstance(result, dict)
        templates = result.get("resourceTemplates")
        assert isinstance(templates, list)
        assert templates == []
