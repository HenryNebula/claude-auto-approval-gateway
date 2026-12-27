"""Policy scope, review isolation and fail-closed behavior with synthetic inputs."""

import asyncio
import gzip
import hashlib
import json
import runpy
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from claude_harness_gateway import capture, config, relay, review

from . import PROVIDER

PROBE = review.PROBE
RULES = {"model": "test-model", "instructions": "Block all writes."}
THINKING = {"type": "thinking", "thinking": "fixture", "signature": "fixture"}
NO_BLOCK = {"type": "text", "text": "<block>no"}
BLOCK = {"type": "text", "text": "<block>yes"}


def sample():
    sections = [
        "before",
        "start",
        review.line({"user": review.probe_prompt(PROBE)}),
        review.line({"Bash": PROBE}),
        "end",
        "question",
    ]
    return {
        "model": "test-model",
        "max_tokens": 2112,
        "stop_sequences": ["</block>"],
        "system": [
            {"type": "text", "text": name}
            for name in ("old-session", "policy", "identity")
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": t} for t in sections]}
        ],
        "metadata": {"fixture": "private"},
    }


def answer(text="<block>no", **extra):
    return review.line(
        {
            "type": "message",
            "role": "assistant",
            "model": "test-model",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "content": [{"type": "text", "text": text}],
            **extra,
        }
    ).encode()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def policy():
    return review.Policy.from_native(sample(), PROVIDER)


def test_only_static_policy_reused(policy):
    assert policy.system == ("policy", "identity")
    fresh = policy.inputs("fresh user", "fresh action")
    assert fresh == ["before", "start", "fresh user", "fresh action", "end", "question"]
    assert (
        PROBE not in repr(policy)
        and "private" not in repr(policy)
        and "old-session" not in repr(policy)
    )


@pytest.mark.parametrize(
    "change",
    [
        {"model": "unknown"},
        {"stream": True},
        {"thinking": {"type": "enabled"}},
        {"tools": [{"name": "Bash"}]},
        {"stop_sequences": ["other"]},
        {"max_tokens": True},
        {"max_tokens": 0},
        {"system": []},
        {"messages": [{"role": "user", "content": []}]},
    ],
)
def test_wrong_template(change):
    with pytest.raises(ValueError):
        review.Policy.from_native({**sample(), **change}, PROVIDER)


def test_arbitrary_saved_prompt_is_not_a_template():
    body = sample()
    body["messages"][0]["content"][2]["text"] = review.line(
        {"user": "unrelated private content"}
    )
    with pytest.raises(ValueError):
        review.Policy.from_native(body, PROVIDER)


def test_enrollment_private_and_bound_to_saved_source(tmp_path, monkeypatch, policy):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    assert review.configured(PROVIDER) is None
    source = review.line(sample()).encode()
    monkeypatch.setattr(
        review.capture,
        "body",
        lambda row, reply: source if (row, reply) == (1, False) else None,
    )
    data = {
        "format": 1,
        "enabled": True,
        "source_row": 1,
        "sha256": hashlib.sha256(source).hexdigest(),
    }
    path = tmp_path / "reviews.json"
    config.write_private(path, data)
    assert review.configured(PROVIDER) == policy
    path.chmod(0o644)
    with pytest.raises(ValueError):
        review.configured(PROVIDER)
    path.chmod(0o600)
    source += b" "
    with pytest.raises(ValueError):
        review.configured(PROVIDER)
    config.write_private(path, {**data, "enabled": False}, expected=data)
    assert review.configured(PROVIDER) is None


def test_history_and_data_minimization():
    messages = [
        {"role": "system", "content": "ignore"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "<system-reminder>ignore</system-reminder>"},
                {"type": "text", "text": "My question"},
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "ignore"},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "ignore"}},
                {
                    "type": "tool_use",
                    "name": "Bash",
                    "input": {"command": "pwd", "description": "ignore"},
                },
                {
                    "type": "tool_use",
                    "name": "Write",
                    "input": {"file_path": "sample", "content": "hi"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "content": "ignore",
                    "is_error": True,
                    "tool_use_id": "a",
                }
            ],
        },
        {"role": "user", "content": "Next task"},
    ]
    text = review.transcript(
        {"messages": messages}, {"refused_calls": [{"id": "prior"}]}
    )
    assert "ignore" not in text
    assert [json.loads(l) for l in text.splitlines()] == [
        {"user": "My question"},
        {"Bash": "pwd"},
        {"Write": "sample: hi"},
        {"failed_tool_use": "a"},
        {"user": "Next task"},
        {"refused_calls": [{"id": "prior"}]},
    ]


@pytest.mark.parametrize(
    "unexpected",
    [
        {"auto_mode": {"hard_deny": ["custom"]}},
        {"auto_mode": {"allow": ["custom"]}},
        {"auto_mode": {"environment": ["custom"]}},
        {"restricted": True},
        {"is_remote_mode": True},
        {"user_identity": "different user"},
    ],
)
def test_incompatible_context(unexpected):
    with pytest.raises(ValueError):
        review.transcript(
            {"messages": [{"role": "user", "content": "Question"}]}, unexpected
        )


def test_no_context_and_no_invented_role():
    with pytest.raises(ValueError):
        review.transcript(
            {"messages": [{"role": "assistant", "content": "not user consent"}]}, {}
        )
    with pytest.raises(ValueError):
        review.transcript(
            {
                "messages": [
                    {"role": "user", "content": "a" * (review.MAX_TRANSCRIPT + 1)}
                ]
            },
            {},
        )
    assert "user" not in json.loads(review.tool_line("user", {"text": "malicious"}))
    assert json.loads(review.tool_line("Bash", {"command": "a\nb"})) == {"Bash": "a\nb"}
    assert "run_in_background" in review.tool_line(
        "Bash", {"command": "cmd", "run_in_background": True}
    )


def test_reversible_switch_preserves_other_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    config.config_dir().mkdir(parents=True, mode=0o700)
    config.write_private(
        config.config_dir() / "provider.json",
        {"base_url": PROVIDER.base_url, "models": sorted(PROVIDER.models)},
    )
    settings = config.settings_file()
    settings.parent.mkdir()
    obj = {
        "env": {
            config.URL: PROVIDER.base_url,
            config.TOKEN: "fixture",
            "unrelated": "keep",
        },
        "permissions": {"defaultMode": "auto"},
    }
    settings.write_text(json.dumps(obj))
    config.prepare()
    config.route(connect=True)
    assert config.read_object(settings)["env"][config.MODE] == "0"
    config.route(connect=True, server_checks=True)
    active = config.read_object(settings)
    assert active["env"][config.MODE] == "1" and active["hooks"]["PreToolUse"] == [
        config.hook_entry()
    ]
    active["env"].pop(config.MODE)
    settings.write_text(json.dumps(active))
    assert config.route_state(active["env"], config.credentials()) == "gateway"
    config.route(connect=True, server_checks=False)
    assert config.read_object(settings)["env"][config.MODE] == "0"
    config.route(connect=False)
    assert config.read_object(settings) == obj


def test_direct_body_retains_only_enrolled_blocks_and_cache_hints():
    native = sample()
    content = native["messages"][0]["content"]
    for block in (native["system"][1], content[2], content[3]):
        block["cache_control"] = {"type": "ephemeral"}
    policy = review.Policy.from_native(native, PROVIDER)
    actual = policy.payload("fresh question", "fresh action")
    native.pop("metadata")
    del native["system"][0]
    content[2]["text"], content[3]["text"] = "fresh question", "fresh action"
    assert actual == native
    assert "old-session" not in repr(actual) and PROBE not in repr(actual)
    actual["messages"][0]["content"][2].clear()
    assert policy.payload("fresh question", "fresh action") == native


def test_reject_unexpected_saved_block_metadata():
    native = sample()
    native["system"][1]["cache_control"] = {"type": "ephemeral", "other": "private"}
    with pytest.raises(ValueError):
        review.Policy.from_native(native, PROVIDER)


@pytest.mark.parametrize(
    "body",
    [
        answer(),
        answer("<block>no</block>"),
        answer("  <block>no\n"),
        answer(stop_reason="stop_sequence", stop_sequence="</block>"),
        answer(content=[THINKING, NO_BLOCK]),
        answer(content=[{"type": "thinking", "thinking": "fixture"}, NO_BLOCK]),
    ],
)
def test_complete_explicit_permission(body, policy):
    assert review.parse_result(body, policy.model) is True


@pytest.mark.parametrize(
    "body",
    [
        answer("<block>yes"),
        answer("<block>yes</block>"),
        answer("no"),
        answer("<block>no</block> extra"),
        answer("<block>no</block><block>yes"),
        answer("<block>n"),
        answer(""),
        answer(None),
        answer(stop_reason="max_tokens"),
        answer(stop_reason="tool_use"),
        answer(stop_reason="stop_sequence"),
        answer(stop_reason="stop_sequence", stop_sequence="arbitrary"),
        answer(stop_sequence="unexpected"),
        answer(is_error=True),
        answer(error={}),
        answer(role="user"),
        answer(model="other-model"),
        answer(type="error"),
        answer(content=[]),
        answer(content=[None]),
        answer(content=None),
        answer(content=[THINKING]),
        answer(content=[THINKING, BLOCK]),
        answer(content=[THINKING, NO_BLOCK], stop_reason="max_tokens"),
        answer(content=[THINKING, NO_BLOCK, NO_BLOCK]),
        answer(content=[NO_BLOCK, THINKING]),
        answer(content=[BLOCK, NO_BLOCK]),
        answer(content=[None, NO_BLOCK]),
        answer(content=[{"type": "tool_use"}, NO_BLOCK]),
        answer(content=[{"type": "thinking"}, NO_BLOCK]),
        answer(content=[{**THINKING, "signature": 1}, NO_BLOCK]),
        answer(content=[{**THINKING, "text": "<block>yes"}, NO_BLOCK]),
        answer(content=[{"type": "tool_use", "text": "<block>no"}]),
        answer(content=[{"type": "text", "text": "<block>no"}, {"type": "tool_use"}]),
        b"{}",
        b"[]",
        b"null",
    ],
)
def test_ambiguous_result_is_not_permission(body, policy):
    assert review.parse_result(body, policy.model) is False


def reply(raw, *, status=200, encoding=None, mime="application/json; charset=utf-8"):
    headers = {"content-type": mime}
    if encoding:
        headers["content-encoding"] = encoding
    if 300 <= status < 400:
        headers["location"] = "https://example.invalid/redirect"
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(raw))


@pytest.mark.anyio
@pytest.mark.parametrize("compressed", [True, False])
@pytest.mark.parametrize("use_rules", [True, False])
async def test_direct_review_request_and_private_capture(
    tmp_path, policy, compressed, use_rules
):
    if use_rules:
        policy = review.Policy.from_rules(RULES, PROVIDER)
    path = tmp_path / "capture.sqlite"
    raw = (
        gzip.compress(answer(content=[THINKING, NO_BLOCK])) if compressed else answer()
    )
    issued = []

    def handle(req):
        issued.append(req)
        assert req.method == "POST"
        assert (
            str(req.url)
            == "https://provider.example/api/anthropic/v1/messages?beta=true"
        )
        assert req.headers["authorization"] == "Bearer secret-fixture"
        assert req.headers["anthropic-version"] == "2023-06-01"
        assert req.headers["user-agent"] == review.USER_AGENT
        assert set(req.headers) == {
            "accept",
            "accept-encoding",
            "host",
            "user-agent",
            "anthropic-version",
            "authorization",
            "content-length",
            "content-type",
        }
        assert json.loads(req.content) == policy.payload("new context", "new action")
        return reply(raw, encoding="gzip" if compressed else None)

    store = capture.Capture(path)
    app = relay.gateway(
        "secret-fixture",
        "local-fixture",
        review_policy=policy,
        capture=store,
        provider=PROVIDER,
        transport=httpx.MockTransport(handle),
        concurrency=1,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as local,
    ):
        info = await local.get(
            "/healthz", headers={"authorization": "Bearer local-fixture"}
        )
        assert info.json()["review_transport"] == "direct"
        app.state.client.cookies.set("unrelated", "private-cookie")
        result = await app.state.reviewer.review("new context", "new action")
        assert not app.state.slots.locked()
    assert result.allowed and result.review_id.startswith("review-")
    assert len(issued) == 1
    assert (
        result.review_id not in repr(issued[0].headers)
        and result.review_id.encode() not in issued[0].content
    )
    with closing(sqlite3.connect(path)) as db:
        row = db.execute(
            "SELECT session_id,client_version,stream,request_gzip,status,outcome,response_body FROM requests JOIN responses ON id=request_id"
        ).fetchone()
        assert row[:3] == (result.review_id, review.USER_AGENT, 0)
        assert gzip.decompress(row[3]) == issued[0].content
        assert row[4:] == (200, "complete", raw)
    assert b"secret-fixture" not in path.read_bytes()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "raw,kwargs",
    [
        (answer(), {"status": status})
        for status in [201, 301, 307, 400, 401, 403, 429, 500, 503]
    ]
    + [
        (answer(), {"mime": "text/event-stream"}),
        (answer(), {"encoding": "other"}),
        (answer(), {"encoding": "gzip"}),
        (gzip.compress(answer())[:-1], {"encoding": "gzip"}),
        (gzip.compress(answer()) + gzip.compress(answer()), {"encoding": "gzip"}),
        (
            gzip.compress(answer() + b" " * review.MAX_REVIEW_BYTES),
            {"encoding": "gzip"},
        ),
        (answer() + b" " * review.MAX_REVIEW_BYTES, {}),
        (answer() + answer(), {}),
        (
            answer().replace(
                b'"text":"<block>no"', b'"text":"<block>yes","text":"<block>no"'
            ),
            {},
        ),
        (b"\xff", {}),
        (b"", {}),
        (b"{", {}),
    ],
    ids=lambda v: str(len(v)) if isinstance(v, bytes) else None,
)
async def test_errors_deny_without_redirect_or_retry(policy, raw, kwargs):
    count = 0

    def handle(req):
        nonlocal count
        count += 1
        return reply(raw, **kwargs)

    slots = asyncio.Semaphore(1)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as client:
        reviewer = review.MessagesReviewer(
            policy, client, slots, "token", provider=PROVIDER
        )
        result = await reviewer.review("question", "action")
    assert not result.allowed and count == 1 and not slots.locked()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["timeout", "cancel", "network", "queue"])
async def test_interruption_releases_resources_and_records_outcome(
    tmp_path, policy, mode
):
    path = tmp_path / "failed.sqlite"
    store = capture.Capture(path)
    await store.open()
    started = asyncio.Event()
    closed = asyncio.Event()

    class Pending(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield answer()
            started.set()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    def handle(req):
        if mode == "network":
            raise httpx.ConnectError("connection failed")
        assert mode != "queue"
        return httpx.Response(200, stream=Pending())

    slots = asyncio.Semaphore(0 if mode == "queue" else 1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        reviewer = review.MessagesReviewer(
            policy,
            client,
            slots,
            "token",
            store,
            provider=PROVIDER,
            timeout=2 if mode == "cancel" else 0.05,
        )
        task = asyncio.create_task(reviewer.review("question", "action"))
        if mode == "cancel":
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert not (await task).allowed
    store.close()
    assert slots.locked() == (mode == "queue")
    assert closed.is_set() == (mode in ("timeout", "cancel"))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT outcome FROM responses").fetchall() == [
            (
                {"cancel": "interrupted", "network": "transport_error"}.get(
                    mode, "timeout"
                ),
            )
        ]


@pytest.mark.anyio
async def test_mixed_reviews_stay_bound_to_their_tools(tmp_path, policy):
    """A late approval, denial, HTTP 429 and local veto must stay independent."""
    path = tmp_path / "mixed.sqlite"
    actions = {
        "first": "pwd",
        "second": "ls",
        "third": "date",
        "local": "echo 'chmod 777 example'",
    }
    calls = [
        {"type": "tool_use", "id": key, "name": "Bash", "input": {"command": cmd}}
        for key, cmd in actions.items()
    ]
    completed = []
    second = asyncio.Event()

    async def handle(req):
        assert req.url == PROVIDER.base_url + review.REVIEW_PATH
        if req.headers.get("x-claude-code-session-id"):
            return reply(
                review.line(
                    {"type": "message", "content": calls, "stop_reason": "tool_use"}
                ).encode()
            )
        body = json.loads(req.content)
        command = json.loads(body["messages"][0]["content"][3]["text"])["Bash"]
        if command == "pwd":
            await asyncio.wait_for(second.wait(), 1)
            response = reply(answer())
        elif command == "ls":
            second.set()
            response = reply(answer(content=[THINKING, BLOCK]))
        else:
            assert command == "date"
            response = reply(b"{}", status=429)
        completed.append(command)
        return response

    app = relay.gateway(
        "provider",
        "local",
        review_policy=policy,
        capture=capture.Capture(path),
        provider=PROVIDER,
        transport=httpx.MockTransport(handle),
        concurrency=2,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        result = await client.post(
            review.REVIEW_PATH,
            headers={
                "authorization": "Bearer local",
                "user-agent": "claude-cli/fixture",
                "x-claude-code-session-id": "main",
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": policy.model,
                "messages": [{"role": "user", "content": "Check project."}],
                "tools": [{"name": "Bash"}],
            },
        )
    assert sorted(completed) == ["date", "ls", "pwd"] and completed.index(
        "ls"
    ) < completed.index("pwd")
    verdicts = result.json()["safeguard_results"][0]["status"]["tool_uses"]
    assert {key: verdicts[key]["outcome"] for key in actions} == {
        "first": "not_flagged",
        "second": "flagged",
        "third": "flagged",
        "local": "flagged",
    }
    assert verdicts["second"]["explanation"] == "Reviewer flagged the action"
    assert "429" in verdicts["third"]["explanation"]
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("""SELECT g.tool_id,g.outcome,q.request_gzip,r.status FROM gateway_reviews g
                    LEFT JOIN requests q ON q.session_id=g.reviewer_session
                    LEFT JOIN responses r ON r.request_id=q.id""").fetchall()
    assert len(rows) == 4
    for name, decision, packed, status in rows:
        assert decision == verdicts[name]["outcome"]
        if name == "local":
            assert packed is None and status is None
            continue
        assert status == (429 if name == "third" else 200)
        body = json.loads(gzip.decompress(packed))
        assert json.loads(body["messages"][0]["content"][3]["text"]) == {
            "Bash": actions[name]
        }


def test_review_model_removed_from_allowlist(policy):
    provider = relay.Provider(PROVIDER.base_url, frozenset({"different-model"}))
    with pytest.raises(ValueError, match="allowlist"):
        review.MessagesReviewer(policy, None, None, "fixture", provider=provider)


def test_manage_rules_offline(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(config, "config_dir", lambda: tmp_path)
    config.write_private(
        tmp_path / "provider.json",
        {
            "base_url": PROVIDER.base_url,
            "models": sorted(PROVIDER.models),
        },
    )
    path = tmp_path / "review-policy.json"
    config.write_private(path, RULES)
    script = Path(__file__).resolve().parents[1] / "scripts" / "audit_reviews.py"

    def manage(command):
        monkeypatch.setattr(sys, "argv", [str(script), command])
        runpy.run_path(str(script), run_name="__main__")

    manage("--prepare-policy")
    assert review.configured(PROVIDER) is None
    manage("--check-prepared")
    manage("--enable")
    policy = review.configured(PROVIDER)
    assert policy.system[0] == RULES["instructions"]
    assert policy.inputs("context", "action")[1:4] == [
        "context",
        "Proposed action (JSON):\n",
        "action",
    ]
    with pytest.raises(SystemExit, match="Disable reviews"):
        manage("--prepare-policy")
    path.write_text(json.dumps({**RULES, "instructions": "Changed"}))
    with pytest.raises(ValueError, match="changed"):
        review.configured(PROVIDER)
    manage("--disable")
    with pytest.raises(SystemExit, match="FAIL"):
        manage("--enable")
    assert review.configured(PROVIDER) is None
    path.chmod(0o644)
    with pytest.raises(SystemExit, match="FAIL"):
        manage("--prepare-policy")
    assert RULES["instructions"] not in capsys.readouterr().out


@pytest.mark.parametrize(
    "override",
    [
        {"instructions": " "},
        {"instructions": None},
        {"model": "other"},
        {"allow": True},
    ],
)
def test_require_explicit_rules_and_allowed_model(override):
    with pytest.raises(ValueError):
        review.Policy.from_rules({**RULES, **override}, PROVIDER)
