from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Protocol

MAX_HTTP_JSON_RESPONSE_BYTES = 1_000_000


class HTTPJSONError(RuntimeError):
    pass


@dataclass(frozen=True)
class HTTPJSONResponse:
    status_code: int
    payload: object | None


class _RawHTTPResponse(Protocol):
    def aiter_raw(self) -> AsyncIterator[bytes]: ...


async def request_json(
    method: str,
    url: str,
    *,
    data: Mapping[str, object] | None = None,
    timeout_seconds: float = 10.0,
    max_response_bytes: int = MAX_HTTP_JSON_RESPONSE_BYTES,
) -> HTTPJSONResponse:
    import httpx

    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    try:
        async with httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=False,
        ) as client:
            async with client.stream(
                method,
                url,
                data=data,
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    return HTTPJSONResponse(response.status_code, None)
                _require_identity_encoding(response.headers.get("content-encoding"))
                _require_bounded_content_length(
                    response.headers.get("content-length"),
                    max_response_bytes=max_response_bytes,
                )
                body = await _read_bounded_raw_body(
                    response,
                    max_response_bytes=max_response_bytes,
                )
    except httpx.HTTPError as exc:
        raise HTTPJSONError("JSON request failed") from exc

    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPJSONError("JSON response was invalid") from exc
    return HTTPJSONResponse(response.status_code, payload)


def _require_identity_encoding(content_encoding: str | None) -> None:
    if content_encoding is None or content_encoding.strip().lower() in {"", "identity"}:
        return
    raise HTTPJSONError("encoded JSON responses are not allowed")


def _require_bounded_content_length(
    content_length: str | None,
    *,
    max_response_bytes: int,
) -> None:
    if content_length is None:
        return
    try:
        declared_length = int(content_length)
    except ValueError as exc:
        raise HTTPJSONError("JSON response content length was invalid") from exc
    if declared_length < 0 or declared_length > max_response_bytes:
        raise HTTPJSONError("JSON response exceeded the size limit")


async def _read_bounded_raw_body(
    response: _RawHTTPResponse,
    *,
    max_response_bytes: int,
) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > max_response_bytes:
            raise HTTPJSONError("JSON response exceeded the size limit")
        body.extend(chunk)
    return bytes(body)
