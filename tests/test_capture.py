"""Exercise the SQLite write path with synthetic traffic only."""

import asyncio
import gzip
import json
import sqlite3
from contextlib import asynccontextmanager, closing

import httpx
import pytest

from claude_harness_gateway import capture, config, relay

from . import PROVIDER

pytestmark = pytest.mark.anyio
AUTH = {
    "authorization": "Bearer local-fixture-token",
    "x-api-key": "never-store-me",
    "cookie": "never-store-me",
    "user-agent": "claude-cli/test (fixture)",
    "x-claude-code-session-id": "session-1",
    "content-type": "application/json",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "beta1,beta2",
}
URL = "/v1/messages?beta=true"
BODY = b'{ "model":"test-model", "messages": [ {"role":"user","content":"synthetic prompt"} ],"max_tokens":2112 }\n'
ANSWER = b'{"type":"message","content":[{"type":"text","text":"fixture decision"}]}'


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(capture, "MIN_FREE", 0)
    dbfile = tmp_path / "requests.sqlite3"
    (tmp_path / "capture.json").write_text(json.dumps({"database": str(dbfile)}))
    return dbfile


@asynccontextmanager
async def run(path, handler):
    store = capture.Capture(path)
    app = relay.gateway(
        "provider-fixture-token",
        "local-fixture-token",
        capture=store,
        provider=PROVIDER,
        transport=httpx.MockTransport(handler),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers=AUTH,
        ) as client,
    ):
        yield client


def answer(req):
    return httpx.Response(
        200,
        headers={"content-type": "application/json", "set-cookie": "never-store-me"},
        stream=httpx.ByteStream(ANSWER),
    )


async def test_capture_and_inspection(path, capsys):
    async with run(path, answer) as client:
        assert (await client.get("/healthz")).json()["capture"] == "enabled"
        assert (await client.post(URL, content=BODY)).content == ANSWER
        for file in path.parent.glob("requests.sqlite3*"):
            assert file.stat().st_mode & 0o777 == 0o600
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute(
                "SELECT session_id,model,max_tokens,stream,status,outcome,request_bytes,response_bytes FROM history"
            ).fetchone() == (
                "session-1",
                "test-model",
                2112,
                0,
                200,
                "complete",
                len(BODY),
                len(ANSWER),
            )
            assert conn.execute(
                "SELECT path,client_version,anthropic_version,anthropic_beta FROM requests"
            ).fetchone() == (URL, "claude-cli/test", "2023-06-01", "beta1,beta2")
            assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert capture.body(1, False) == BODY
        assert capture.body(1, True) == ANSWER
        assert capture.history(1, True) == 0
        output = capsys.readouterr().out
        assert (
            "nonstream" in output
            and "fixture decision" not in output
            and "synthetic prompt" not in output
        )
    for secret in (
        b"never-store-me",
        b"provider-fixture-token",
        b"local-fixture-token",
    ):
        assert secret not in path.read_bytes()


async def test_no_rejected_or_health_records(path):
    def fail(req):
        pytest.fail("Unexpected provider call")

    async with run(path, fail) as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (
            await client.post(
                URL, headers={"Authorization": "Bearer invalid"}, content=BODY
            )
        ).status_code == 401
        assert (await client.post(URL, content=b"invalid")).status_code == 400
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM requests").fetchone() == (0,)


async def test_interleaved_sessions_and_restart(path):
    async def send(req):
        await asyncio.sleep(0.005)
        return httpx.Response(
            200,
            stream=httpx.ByteStream(req.headers["x-claude-code-session-id"].encode()),
        )

    async with run(path, send) as client:
        responses = await asyncio.gather(
            *[
                client.post(
                    URL,
                    headers={"x-claude-code-session-id": str(i)},
                    content=BODY.replace(b"synthetic prompt", str(i).encode()),
                )
                for i in range(8)
            ]
        )
        assert all(r.status_code == 200 for r in responses)
    async with run(path, answer) as client:
        await client.post(URL, content=BODY)
    with closing(sqlite3.connect(path)) as db:
        records = db.execute(
            "SELECT session_id,request_gzip,response_body FROM requests JOIN responses ON id=request_id ORDER BY id"
        ).fetchall()
        assert len(records) == 9
        for session, compressed, reply in records[:-1]:
            assert (
                json.loads(gzip.decompress(compressed))["messages"][0]["content"]
                == session
                == reply.decode()
            )
        assert records[-1][2] == ANSWER


async def test_chunked_response_limit_does_not_truncate_relay(path, monkeypatch):
    monkeypatch.setattr(capture, "MAX_REPLY", 10)

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: hello"
            yield b" world\r\n\r\n"

    def send(req):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Events()
        )

    streamed = BODY.replace(b"{ ", b'{"stream":true, ', 1)
    async with run(path, send) as client:
        r = await client.post(URL, content=streamed)
        assert r.content == b"data: hello world\r\n\r\n"
    assert capture.body(1, False) == streamed
    assert capture.body(1, True) == r.content[:10]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT stream,response_bytes,truncated FROM history"
        ).fetchone() == (1, len(r.content), 1)


async def test_compressed_failure_response(path):
    packed = gzip.compress(ANSWER)

    def send(req):
        return httpx.Response(
            429, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(packed)
        )

    async with run(path, send) as client:
        r = await client.post(URL, content=BODY)
        assert r.content == ANSWER
    assert capture.body(1, True) == packed
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT status,content_encoding FROM responses"
        ).fetchone() == (429, "gzip")


async def test_transport_errors_no_details(path):
    def fail(req):
        raise httpx.ReadTimeout("secret detail")

    async with run(path, fail) as client:
        assert (await client.post(URL, content=BODY)).status_code == 502
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT outcome,status FROM history").fetchone() == (
            "transport_error",
            None,
        )
    assert b"secret detail" not in path.read_bytes()


async def test_missing_space_does_not_break_relay(path, monkeypatch):
    monkeypatch.setattr(capture, "MIN_FREE", 10**30)
    async with run(path, answer) as client:
        assert (await client.post(URL, content=BODY)).content == ANSWER
        assert (await client.get("/healthz")).json()["capture"] == "degraded"
        assert not path.exists()
        monkeypatch.setattr(capture, "MIN_FREE", 0)
        assert (await client.post(URL, content=BODY)).content == ANSWER
        assert (await client.get("/healthz")).json()["capture"] == "enabled"
        assert capture.body(1, False) == BODY


async def test_unprotected_storage_rejected(path):
    path.parent.chmod(0o755)
    async with run(path, answer) as client:
        assert (await client.post(URL, content=BODY)).content == ANSWER
        assert not path.exists()
    path.parent.chmod(0o700)
    link = path.parent / "fake"
    link.write_text("unchanged")
    path.symlink_to(link)
    async with run(path, answer) as client:
        assert (await client.post(URL, content=BODY)).content == ANSWER
        assert link.read_text() == "unchanged"


async def test_required_mount(path):
    (path.parent / "capture.json").write_text(
        json.dumps({"database": str(path), "mount": str(path.parent / "not-mounted")})
    )
    with pytest.raises(ValueError):
        capture.configured_path()
    assert not path.exists()


async def test_disconnect_records_partial(path):
    store = capture.Capture(path)
    await store.open()
    item = await store.start(BODY, json.loads(BODY), httpx.Headers(AUTH), URL)

    async def partial(scope, receive, send):
        await send({"type": "http.response.body", "body": b"part", "more_body": True})

    async def disconnected(_):
        raise ConnectionResetError()

    response = relay.ReleasedStream(
        partial, httpx.Response(200), asyncio.Semaphore(0), item
    )
    with pytest.raises(ConnectionResetError):
        await response({}, None, disconnected)
    store.close()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT outcome,response_body FROM responses").fetchone() == (
            "interrupted",
            b"part",
        )
