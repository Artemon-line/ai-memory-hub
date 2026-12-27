from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest

from memory.api.http_json import HTTPJSONError, request_json


class _RawStream(httpx.AsyncByteStream):
    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.content


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: async_client(transport=transport, **kwargs),
    )


@pytest.mark.asyncio
async def test_request_json_reads_bounded_identity_response(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept"] == "application/json"
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            stream=_RawStream(b'{"issuer":"https://issuer.example"}'),
        )

    _install_transport(monkeypatch, handler)

    response = await request_json("GET", "https://issuer.example/.well-known/openid-configuration")

    assert response.status_code == 200
    assert response.payload == {"issuer": "https://issuer.example"}


@pytest.mark.asyncio
@pytest.mark.parametrize("content_encoding", ["gzip", "gzip, br"])
async def test_request_json_rejects_encoded_response(
    monkeypatch: pytest.MonkeyPatch,
    content_encoding: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": content_encoding},
            stream=_RawStream(b"encoded response body"),
        )

    _install_transport(monkeypatch, handler)

    with pytest.raises(HTTPJSONError, match="encoded JSON responses are not allowed"):
        await request_json("GET", "https://issuer.example/jwks")


@pytest.mark.asyncio
async def test_request_json_rejects_oversized_raw_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_RawStream(b'{"value":"too large"}'))

    _install_transport(monkeypatch, handler)

    with pytest.raises(HTTPJSONError, match="JSON response exceeded the size limit"):
        await request_json(
            "GET",
            "https://issuer.example/jwks",
            max_response_bytes=8,
        )


@pytest.mark.asyncio
async def test_request_json_does_not_read_error_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            headers={"Content-Encoding": "gzip"},
            stream=_RawStream(b"untrusted error body"),
        )

    _install_transport(monkeypatch, handler)

    response = await request_json("GET", "https://issuer.example/jwks")

    assert response.status_code == 502
    assert response.payload is None
