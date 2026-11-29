from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from memory.ingestion.thread_models import MCPResponseFormat
from memory.interfaces.mcp_response_format import (
    format_fact_search_response,
    format_profile_response,
    format_retrieve_response,
    format_search_response,
)
from memory.interfaces.mcp_server import _deterministic_sort, _paginate

_POST_ROUTES = {
    "memory_validate": "/memory/save",
    "memory_search": "/operator/memory/search",
    "memory_retrieve": "/operator/memory/retrieve",
    "memory_fact_search": "/operator/memory/facts/search",
    "memory_profile_get": "/operator/memory/profile/get",
    "memory_fact_supersede": "/operator/memory/facts/supersede",
    "memory_pending_approve": "/operator/memory/pending/approve",
    "memory_pending_reject": "/operator/memory/pending/reject",
}


def call_operator_adapter(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Exercise removed adapters through their explicit operator HTTP workflow."""
    route = _POST_ROUTES.get(name)
    if route is None:
        return None
    payload = dict(arguments)
    if name == "memory_validate":
        payload = arguments.get("conversation_json", {})
    elif name == "memory_search":
        payload["top_k"] = 100
    auth_headers = {
        key: value for key, value in headers.items() if key.lower() == "authorization"
    }
    response_format = arguments.get("response_format", MCPResponseFormat.CONCISE.value)
    if response_format not in {
        MCPResponseFormat.CONCISE.value,
        MCPResponseFormat.DETAILED.value,
    }:
        return {
            "status": "error",
            "error_code": "invalid_input",
            "error_message": "response_format must be one of: concise, detailed",
        }
    if name in {"memory_search", "memory_fact_search", "memory_profile_get"}:
        limit = arguments.get("limit")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100
        ):
            return {
                "status": "error",
                "error_code": "invalid_input",
                "error_message": "limit must be an integer between 1 and 100",
            }
    response = client.post(route, json=payload, headers=auth_headers)
    if response.status_code < 400:
        result = response.json()
        if name == "memory_search":
            rows = result.get("results", [])
            sorted_rows = _deterministic_sort(
                [row for row in rows if isinstance(row, dict)]
                if isinstance(rows, list)
                else []
            )
            try:
                paged_rows, next_cursor = _paginate(
                    sorted_rows,
                    limit=int(arguments.get("limit") or arguments.get("top_k") or 5),
                    cursor=arguments.get("cursor"),
                )
            except ValueError as exc:
                return {
                    "status": "error",
                    "error_code": "invalid_input",
                    "error_message": str(exc),
                }
            result["results"] = paged_rows
            result["cursor"] = next_cursor
            formatted = format_search_response(result, str(response_format))
            formatted["cursor"] = next_cursor
            return formatted
        if name == "memory_retrieve":
            result.setdefault("id", arguments.get("id"))
            return format_retrieve_response(result, str(response_format))
        if name == "memory_fact_search":
            return format_fact_search_response(
                result, str(response_format), limit=arguments.get("limit")
            )
        if name == "memory_profile_get":
            return format_profile_response(
                result, str(response_format), limit=arguments.get("limit")
            )
        return result
    detail = response.json().get("detail")
    if isinstance(detail, dict):
        return {
            "status": "not_found" if response.status_code == 404 else "error",
            **detail,
        }
    return {
        "status": "not_found" if response.status_code == 404 else "error",
        "error_code": (
            "not_found"
            if response.status_code == 404
            else "permission_denied"
            if response.status_code == 403
            else "invalid_input"
        ),
        "error_message": str(detail),
    }
