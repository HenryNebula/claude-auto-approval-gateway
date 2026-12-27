"""No provider traffic. Exercise the actual ASGI app with synthetic Messages."""

import asyncio
import gzip
import json
import sqlite3
from contextlib import closing

import httpx
import pytest

from claude_harness_gateway import bridge, capture, relay
from claude_harness_gateway.review import Verdict

from . import PROVIDER

pytestmark = pytest.mark.anyio
HEADERS = {
    "authorization": "Bearer local",
    "user-agent": "claude-cli/fixture",
    "x-claude-code-session-id": "primary",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": bridge.BETA,
}
CHECKS = [{"type": bridge.CHECK, "classifier_context": {"v": 1, "auto_mode": {}}}]
QUERY = {
    "model": "test-model",
    "stream": True,
    "tools": [{"name": "Bash"}],
    "messages": [{"role": "user", "content": "Check the project."}],
    "safeguards": CHECKS,
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Reviewer:
    def __init__(self, allow=True):
        self.calls = []
        self.allow = allow

    async def review(self, history, action):
        self.calls.append((history, action))
        return Verdict(self.allow, "reviewed" if self.allow else "denied", "child")


def tool(key="call_a", command="python3 -V"):
    return {
        "id": key,
        "type": "tool_use",
        "name": "Bash",
        "input": {"command": command},
    }


def stream(*calls, existing=None, reason="tool_use"):
    events = [{"type": "message_start", "message": {"role": "assistant"}}]
    for index, call in enumerate(calls):
        events.append(
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {**call, "input": {}},
            }
        )
        args = json.dumps(call["input"], ensure_ascii=False)
        for part in (args[:3], args[3:13], args[13:]):
            events.append(
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": part},
                }
            )
        events.append({"type": "content_block_stop", "index": index})
    delta = {"stop_reason": reason, "stop_sequence": None}
    if existing is not None:
        delta["safeguard_results"] = existing
    events.extend(
        [
            {"type": "message_delta", "delta": delta, "usage": {"output_tokens": 29}},
            {"type": "message_stop"},
        ]
    )
    return b": hello\r\n\r\n" + b"".join(
        b"event: "
        + e["type"].encode()
        + b"\r\ndata: "
        + bridge.encoded(e)
        + b"\r\n\r\n"
        for e in events
    )


def terminal(raw):
    events = [
        json.loads(row[5:]) for row in raw.splitlines() if row.startswith(b"data:")
    ]
    assert events[-1]["type"] == "message_stop"
    assert events[-2]["usage"] == {"output_tokens": 29}
    return events[-2]["delta"]["safeguard_results"][0]["status"]["tool_uses"]


async def request(
    raw,
    reviewer,
    *,
    payload=QUERY,
    store=None,
    compressed=False,
    mime="text/event-stream",
    status=200,
):
    def handle(req):
        assert req.url == PROVIDER.base_url + relay.MESSAGES + "?beta=true"
        assert json.loads(req.content) == payload
        headers = {"content-type": mime}
        if compressed:
            headers["content-encoding"] = "gzip"
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(raw))

    app = relay.gateway(
        "upstream",
        "local",
        provider=PROVIDER,
        transport=httpx.MockTransport(handle),
        capture=store,
        concurrency=1,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        app.state.reviewer = reviewer
        response = await client.post(
            "/v1/messages?beta=true", headers=HEADERS, json=payload
        )
        assert app.state.slots._value == 1
        return response


@pytest.mark.parametrize("requested", [True, False])
@pytest.mark.parametrize("permit", [True, False])
async def test_stream_with_or_without_safeguards_field(requested, permit):
    payload = dict(QUERY)
    if not requested:
        payload.pop("safeguards")
    raw = stream(tool(command="printf '✓'"))
    reviewer = Reviewer(permit)
    result = await request(raw, reviewer, payload=payload)
    assert result.status_code == 200
    assert result.content.startswith(raw.split(b"event: message_delta")[0])
    assert result.content.endswith(
        b'event: message_stop\r\ndata: {"type":"message_stop"}\r\n\r\n'
    )
    assert terminal(result.content)["call_a"]["outcome"] == (
        "not_flagged" if permit else "flagged"
    )
    assert len(reviewer.calls) == 1
    assert json.loads(reviewer.calls[0][1]) == {"Bash": "printf '✓'"}


async def test_one_byte_chunks_and_early_forwarding():
    raw = stream(tool(command="printf '✅'"))
    chunks_read = 0

    async def chunks():
        nonlocal chunks_read
        for b in raw:
            chunks_read += 1
            yield bytes([b])

    rel = []
    reviewer = Reviewer()
    out = bridge.Bridge(reviewer, QUERY, bridge.BETA).stream(
        chunks(), lambda: rel.append(True)
    )
    first = await anext(out)
    assert chunks_read < len(raw) and not reviewer.calls and not rel
    data = first + b"".join([b async for b in out])
    assert rel == [True] and terminal(data)["call_a"]["outcome"] == "not_flagged"


async def test_mixed_tool_ids_veto_and_concurrent_review():
    reviewer = Reviewer()
    data = stream(
        tool("first", "pwd"),
        tool("blocked", "printf test # chmod 777 marker"),
        tool("third", "ls"),
    )
    r = await request(data, reviewer)
    decisions = terminal(r.content)
    assert {k: v["outcome"] for k, v in decisions.items()} == {
        "first": "not_flagged",
        "blocked": "flagged",
        "third": "not_flagged",
    }
    assert [json.loads(c[1])["Bash"] for c in reviewer.calls] == ["pwd", "ls"]


async def test_existing_provider_verdict_never_replaced():
    raw = stream(
        tool(),
        existing=[{"type": "dangerous_tool_use", "status": {"type": "unavailable"}}],
    )
    reviewer = Reviewer()
    assert (await request(raw, reviewer)).content == raw
    assert not reviewer.calls


@pytest.mark.parametrize(
    "raw",
    [
        stream(tool(), tool()),
        stream(tool()).replace(b'"type":"content_block_stop"', b'"type":"ping"'),
        stream(tool()).split(b"event: message_stop")[0],
        stream(tool()).replace(b"input_json_delta", b"text_delta"),
        stream(tool()).replace(b'"id":"call_a"', b'"id":""'),
        stream(tool()).replace(b"event: message_delta", b"event: message_stop"),
        b"data: not-json\n\n",
    ],
)
async def test_invalid_stream_never_signals_approval(raw):
    reviewer = Reviewer()
    r = await request(raw, reviewer)
    assert not reviewer.calls
    assert b"not_flagged" not in r.content and b"event: error" in r.content


@pytest.mark.parametrize(
    "context",
    [
        {"v": 2},
        {"v": 1, "auto_mode": {"hard_deny": ["custom"]}},
        {"v": 1, "restricted": True},
    ],
)
async def test_unknown_context_denied(context):
    reviewer = Reviewer()
    payload = {
        **QUERY,
        "safeguards": [{"type": bridge.CHECK, "classifier_context": context}],
    }
    r = await request(stream(tool()), reviewer, payload=payload)
    assert not reviewer.calls and terminal(r.content)["call_a"]["outcome"] == "flagged"


async def test_truncation_and_empty_results():
    reviewer = Reviewer()
    truncated = await request(stream(tool(), reason="max_tokens"), reviewer)
    assert terminal(truncated.content)["call_a"]["outcome"] == "flagged"
    done = await request(stream(reason="end_turn"), reviewer)
    assert terminal(done.content) == {} and not reviewer.calls


@pytest.mark.parametrize("streaming", [True, False])
async def test_capture_is_upstream_wire_plus_separate_decisions(tmp_path, streaming):
    db = tmp_path / "capture.db"
    reviewer = Reviewer()
    raw = (
        stream(tool())
        if streaming
        else bridge.encoded(
            {"type": "message", "stop_reason": "tool_use", "content": [tool()]}
        )
    )
    original = gzip.compress(raw)
    response = await request(
        original,
        reviewer,
        store=capture.Capture(db),
        compressed=True,
        mime="text/event-stream" if streaming else "application/json",
        payload={**QUERY, "stream": streaming},
    )
    assert "content-encoding" not in response.headers
    if streaming:
        assert terminal(response.content)["call_a"]["outcome"] == "not_flagged"
    else:
        assert (
            response.json()["safeguard_results"][0]["status"]["tool_uses"]["call_a"][
                "outcome"
            ]
            == "not_flagged"
        )
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT response_body,outcome FROM responses"
        ).fetchone() == (original, "complete")
        assert conn.execute(
            "SELECT tool_id,reviewer_session,outcome FROM gateway_reviews"
        ).fetchall() == [("call_a", "child", "not_flagged")]


async def test_native_review_and_upstream_errors_pass_through():
    reviewer = Reviewer()
    raw = b'{"type":"message","content":[{"type":"text","text":"sample"}]}'
    payload = {
        k: v for k, v in QUERY.items() if k not in ("safeguards", "tools", "stream")
    }
    r = await request(raw, reviewer, mime="application/json", payload=payload)
    assert r.content == raw
    r = await request(b"rate limited", reviewer, status=429, mime="text/plain")
    assert r.status_code == 429 and r.content == b"rate limited"
    assert not reviewer.calls


async def test_invalid_nonstream_and_duplicate_fields():
    reviewer = Reviewer()
    raw = b'{"type":"message","content":[],"content":[]}'
    r = await request(
        raw, reviewer, mime="application/json", payload={**QUERY, "stream": False}
    )
    assert r.status_code == 502 and not reviewer.calls


async def test_queue_slot_released_before_nested_review():
    reviewer = Reviewer()

    async def review(history, action):
        assert not app.state.slots.locked()
        await asyncio.wait_for(app.state.slots.acquire(), timeout=0.1)
        app.state.slots.release()
        return Verdict(True, "fixture")

    reviewer.review = review

    def handle(req):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(stream(tool())),
        )

    app = relay.gateway(
        "upstream",
        "local",
        provider=PROVIDER,
        transport=httpx.MockTransport(handle),
        concurrency=1,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        app.state.reviewer = reviewer
        r = await client.post("/v1/messages", headers=HEADERS, json=QUERY)
        assert terminal(r.content)["call_a"]["outcome"] == "not_flagged"
        assert app.state.slots._value == 1
