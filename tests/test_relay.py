"""Provider traffic is entirely simulated in memory."""

import asyncio
import gzip
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from claude_harness_gateway import relay

from . import PROVIDER

pytestmark = pytest.mark.anyio
HEADERS = {
    "Authorization": "Bearer local",
    "User-Agent": "claude-cli/test",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "example",
    "X-Claude-Code-Session-Id": "session-A",
    "content-type": "application/json",
}
BODY = b'{ "model":"test-model", "messages": [ {"role":"user","content":"sensitive prompt"} ] }\n'
URL = "/v1/messages?beta=true"
QUOTA = "/api/monitor/usage/quota/limit"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def proxy(handler, reads=()):
    app = relay.gateway(
        "secret",
        "local",
        provider=PROVIDER,
        transport=httpx.MockTransport(handler),
        read_paths=frozenset(reads),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        yield client


def reject(req):
    pytest.fail("No upstream call is permitted in this test")


async def test_health_is_local():
    async with proxy(reject) as client:
        assert (await client.get("/healthz")).status_code == 401
        r = await client.get("/healthz", headers=HEADERS)
        assert r.json() == {"service": "claude-harness-gateway", "status": "ok"}


@pytest.mark.parametrize(
    ("path", "changed", "body", "expected"),
    [
        ("/v1/models", {}, BODY, 404),
        ("/v1/messages/count_tokens", {}, BODY, 404),
        ("/v1/messages?unexpected=true", {}, BODY, 404),
        ("/v1/messages/", {}, BODY, 404),
        ("/anything", {}, BODY, 404),
        (QUOTA, {}, BODY, 404),
        (URL, {"authorization": "Bearer invalid"}, BODY, 401),
        (URL, {"user-agent": "some-other-client"}, BODY, 403),
        (URL, {"x-claude-code-session-id": ""}, BODY, 403),
        (URL, {"content-type": "text/plain"}, BODY, 415),
        (URL, {}, BODY.replace(b"test-model", b"other"), 400),
        (URL, {}, b'{"model":"other","model":"test-model","messages":[{}]}', 400),
        (URL, {}, b"{", 400),
        (URL, {}, b"null", 400),
    ],
)
async def test_local_rejection(path, changed, body, expected):
    headers = httpx.Headers(HEADERS)
    headers.update(changed)
    async with proxy(reject) as client:
        result = await client.post(path, headers=headers, content=body)
        assert result.status_code == expected


@pytest.mark.parametrize("stream", [True, False])
async def test_native_classifier_and_stream_unchanged(stream, capsys):
    calls = []
    body = BODY if not stream else BODY.replace(b"{ ", b'{"stream":true, ', 1)
    response = (
        b'data: {"type":"content_block_start","content_block":{"type":"tool_use","id":"call_example"}}\r\n\r\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}\r\n\r\n'
        if stream
        else b'{"type":"message","content":[{"type":"text","text":"sample verdict"}]}'
    )

    def send(req):
        assert req.method == "POST"
        assert (
            str(req.url)
            == "https://provider.example/api/anthropic/v1/messages?beta=true"
        )
        assert req.headers["authorization"] == "Bearer secret"
        assert req.headers["host"] == "provider.example"
        assert "cookie" not in req.headers and "x-api-key" not in req.headers
        for k, v in HEADERS.items():
            if k != "Authorization":
                assert req.headers[k] == v
        assert req.content == body
        calls.append(req.method)
        return httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream" if stream else "application/json",
                "set-cookie": "sensitive cookie",
            },
            stream=httpx.ByteStream(response),
        )

    async with proxy(send) as client:
        result = await client.post(
            URL,
            headers={**HEADERS, "x-api-key": "private", "cookie": "private"},
            content=body,
        )
    assert calls == ["POST"]
    assert result.content == response
    assert "set-cookie" not in result.headers
    output = capsys.readouterr().out
    assert "status=200" in output
    for private in (
        "private",
        "secret",
        "session-A",
        "sensitive",
        "call_example",
        "sample verdict",
    ):
        assert private not in output


async def test_429_and_compression():
    def send(req):
        return httpx.Response(
            429,
            headers={"Retry-After": "4", "Content-Encoding": "gzip"},
            stream=httpx.ByteStream(gzip.compress(b"busy")),
        )

    async with proxy(send) as client:
        result = await client.post(URL, headers=HEADERS, content=BODY)
    assert (
        result.status_code == 429
        and result.headers["retry-after"] == "4"
        and result.content == b"busy"
    )


async def test_no_retry_no_redirect_no_leaked_slots():
    count = 0

    def send(req):
        nonlocal count
        count += 1
        assert req.url.host == "provider.example"
        if count % 2:
            return httpx.Response(307, headers={"Location": "https://example.invalid/"})
        raise httpx.ReadTimeout("private upstream error")

    async with proxy(send) as client:
        async with asyncio.timeout(2):
            for _ in range(6):
                result = await client.post(URL, headers=HEADERS, content=BODY)
                assert result.status_code == 502 and "private" not in result.text
    assert count == 6


async def test_concurrent_sessions_are_independent():
    active = peak = 0

    async def send(req):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        msg = json.loads(req.content)["messages"][0]["content"]
        assert msg == req.headers["X-Claude-Code-Session-Id"]
        await asyncio.sleep(0.02)
        active -= 1
        return httpx.Response(200, stream=httpx.ByteStream(msg.encode()))

    async with proxy(send) as client:
        ids = [f"session-{i}" for i in range(6)]
        responses = await asyncio.gather(
            *[
                client.post(
                    URL,
                    headers={**HEADERS, "X-Claude-Code-Session-Id": i},
                    content=BODY.replace(b"sensitive prompt", i.encode()),
                )
                for i in ids
            ]
        )
    assert [r.text for r in responses] == ids
    assert peak == 2


async def test_unconfigured_read_path_is_not_routed():
    async with proxy(reject) as client:
        assert (await client.get(QUOTA, headers=HEADERS)).status_code == 404


async def test_read_method_is_get_only():
    async with proxy(reject, reads=[QUOTA]) as client:
        post = await client.post(QUOTA, headers=HEADERS, content=BODY)
        delete = await client.delete(QUOTA, headers=HEADERS)
    assert post.status_code == 405 and delete.status_code == 405


@pytest.mark.parametrize(
    "path",
    [
        "/v1/messages",
        "/healthz",
        "relative",
        "/api/../secret",
        "/api/with query",
        "/a?b",
    ],
)
def test_gateway_rejects_unusable_read_paths(path):
    with pytest.raises(ValueError):
        relay.gateway(
            "secret", "local", provider=PROVIDER, read_paths=frozenset({path})
        )


async def test_read_passthrough(capsys):
    def send(req):
        assert req.method == "GET"
        assert str(req.url) == "https://provider.example" + QUOTA
        assert req.headers["authorization"] == "Bearer secret"
        assert req.headers["accept"] == "application/json"
        assert req.headers["host"] == "provider.example"
        return httpx.Response(200, json={"data": {"planName": "GLM Coding Pro"}})

    async with proxy(send, reads=[QUOTA]) as client:
        assert (await client.get(QUOTA)).status_code == 401
        assert (await client.get(QUOTA + "?x=1", headers=HEADERS)).status_code == 404
        result = await client.get(QUOTA, headers=HEADERS)
    assert result.status_code == 200
    assert result.json() == {"data": {"planName": "GLM Coding Pro"}}
    assert result.headers["content-type"] == "application/json"
    output = capsys.readouterr().out
    assert f"read {QUOTA} status=200" in output
    assert "secret" not in output


async def test_multiple_read_paths_keep_their_own_paths():
    def send(req):
        return httpx.Response(200, json={"echo": str(req.url.path)})

    other = "/api/monitor/usage/quota/usage"
    async with proxy(send, reads=[QUOTA, other]) as client:
        for path in (QUOTA, other):
            result = await client.get(path, headers=HEADERS)
            assert result.status_code == 200
            assert result.json() == {"echo": path}


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            lambda req: httpx.Response(
                302, headers={"Location": "https://example.invalid/"}
            ),
            502,
        ),
        (lambda req: httpx.Response(404, json={"error": "no dashboard"}), 404),
    ],
)
async def test_read_upstream_reply(reply, expected):
    def send(req):
        return reply(req)

    async with proxy(send, reads=[QUOTA]) as client:
        result = await client.get(QUOTA, headers=HEADERS)
    assert result.status_code == expected


async def test_read_transport_error():
    def send(req):
        raise httpx.ReadTimeout("private upstream error")

    async with proxy(send, reads=[QUOTA]) as client:
        result = await client.get(QUOTA, headers=HEADERS)
    assert result.status_code == 502 and "private" not in result.text
