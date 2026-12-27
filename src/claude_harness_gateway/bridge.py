"""Attach fresh, tool-ID-bound reviews to complete Messages responses only."""

from __future__ import annotations

import asyncio
import json
import re

from .policy import hard_block
from .relay import unique_fields
from .review import MAX_ACTION, MAX_TRANSCRIPT, Verdict, tool_line, transcript

CHECK = "dangerous_tool_use"
BETA = "dangerous-tool-use-2026-09-03"
MAX_CALLS = 32
MAX_FRAME = 2 * 1024**2
MAX_JSON = 32 * 1024**2
BREAK = re.compile(rb"\r?\n\r?\n")


def encoded(obj):
    return json.dumps(
        obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def require(condition):
    if not condition:
        raise ValueError("Incomplete or ambiguous Messages response")


def context_for(payload, beta):
    if "safeguards" not in payload:
        return {}
    checks = payload["safeguards"]
    require(
        isinstance(checks, list) and len(checks) == 1 and checks[0]["type"] == CHECK
    )
    require(BETA in {b.strip() for b in beta.split(",")})
    context = checks[0]["classifier_context"]
    require(type(context["v"]) is int and context["v"] == 1)
    return context


class Collector:
    """Collect tool blocks, including fragmented JSON, without retaining prose."""

    def __init__(self):
        self.active = {}
        self.calls = []
        self.indices = set()

    def event(self, event):
        kind = event["type"]
        if kind not in {
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
        }:
            return
        index = event["index"]
        require(type(index) is int and index >= 0)
        if kind == "content_block_start":
            require(index not in self.indices)
            self.indices.add(index)
            block = event["content_block"]
            if block.get("type") == "tool_use":
                require(len(self.calls) < MAX_CALLS)
                self.calls.append(block)
                self.active[index] = (block, bytearray())
            else:
                self.active[index] = None
            return
        require(index in self.active)
        current = self.active[index]
        if kind == "content_block_stop":
            self.active.pop(index)
        if current is None:
            return
        block, buf = current
        if kind == "content_block_delta":
            delta = event["delta"]
            require(
                delta["type"] == "input_json_delta"
                and isinstance(delta["partial_json"], str)
            )
            buf.extend(delta["partial_json"].encode())
            require(len(buf) <= MAX_ACTION)
        elif buf:
            require(block.get("input", {}) == {})
            block["input"] = json.loads(buf, object_pairs_hook=unique_fields)


async def frames(chunks):
    """Forward non-terminal frames in their original encoding and line endings."""
    pending = bytearray()
    async for chunk in chunks:
        start = max(0, len(pending) - 3)
        pending.extend(chunk)
        while match := BREAK.search(pending, start):
            require(match.end() <= MAX_FRAME)
            frame = bytes(pending[: match.end()])
            del pending[: match.end()]
            start = 0
            yield frame
        require(len(pending) <= MAX_FRAME)
    require(not pending.strip())


def read_event(frame):
    lines = frame.splitlines()
    data = b"\n".join(row[5:].lstrip() for row in lines if row.startswith(b"data:"))
    if not data or data == b"[DONE]":
        return None
    obj = json.loads(data, object_pairs_hook=unique_fields)
    require(isinstance(obj, dict) and isinstance(obj.get("type"), str))
    names = [row[6:].strip().decode() for row in lines if row.startswith(b"event:")]
    require(not names or names == [obj["type"]])
    return obj


def replace_data(frame, obj):
    ending = b"\r\n" if frame.endswith(b"\r\n") else b"\n"
    lines = []
    replaced = False
    for row in frame.splitlines(keepends=True):
        if row.startswith(b"data:"):
            if not replaced:
                lines.append(b"data: " + encoded(obj) + ending)
                replaced = True
        else:
            lines.append(row)
    require(replaced)
    return b"".join(lines)


class Bridge:
    """Created per main request. Never run a reviewer on a reviewer request."""

    def __init__(self, reviewer, payload, beta, exchange=None):
        self.reviewer = reviewer
        self.payload = payload
        self.beta = beta
        self.exchange = exchange
        self.failed = False

    async def annotate(self, target, calls):
        if "safeguard_results" in target:
            return False
        require(len(calls) <= MAX_CALLS)
        ids = [call["id"] for call in calls]
        require(all(isinstance(key, str) and key and len(key) <= 512 for key in ids))
        require(len(set(ids)) == len(ids))
        invalid = Verdict(False, "Incomplete action or unsupported safety context")
        history = ""
        actions = []
        if calls:
            try:
                require(target.get("stop_reason") == "tool_use")
                context = context_for(self.payload, self.beta)
                history = transcript(self.payload, context)
                for call in calls:
                    require(len(encoded(call["input"])) <= MAX_ACTION)
                    actions.append(tool_line(call["name"], call["input"]))
            except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
                history = ""

        async def evaluate(index):
            call = calls[index]
            if isinstance(call.get("input"), dict):
                reason = hard_block(call.get("name"), call["input"])
                if reason:
                    return Verdict(False, reason)
            if not history:
                return invalid
            # Other proposed operations can affect the risk of this action.
            prior = history + "".join(actions[:index])
            if len(prior.encode()) > MAX_TRANSCRIPT:
                return invalid
            return await self.reviewer.review(prior, actions[index])

        reviews = await asyncio.gather(*(evaluate(i) for i in range(len(calls))))
        tool_uses = {}
        for key, review in zip(ids, reviews, strict=True):
            allowed = review.allowed is True
            item = {
                "type": "evaluated",
                "outcome": "not_flagged" if allowed else "flagged",
            }
            if not allowed:
                item["explanation"] = review.reason
            tool_uses[key] = item
            if self.exchange:
                self.exchange.reviews.append(
                    (key, review.review_id, item["outcome"], review.reason)
                )
        target["safeguard_results"] = [
            {"type": CHECK, "status": {"type": "available", "tool_uses": tool_uses}}
        ]
        return True

    async def message(self, chunks, release):
        raw = bytearray()
        async for chunk in chunks:
            raw.extend(chunk)
            require(len(raw) <= MAX_JSON)
        release()
        obj = json.loads(raw, object_pairs_hook=unique_fields)
        require(obj.get("type") == "message" and isinstance(obj["content"], list))
        calls = [b for b in obj["content"] if b["type"] == "tool_use"]
        return encoded(obj) if await self.annotate(obj, calls) else bytes(raw)

    async def stream(self, chunks, release):
        collector = Collector()
        started = stopped = False
        last = None
        tail = []
        size = 0
        async for frame in frames(chunks):
            event = read_event(frame)
            if event is not None:
                kind = event["type"]
                require(not stopped)
                if kind == "error":
                    self.failed = True
                    yield frame
                    return
                if kind == "message_start":
                    require(not started)
                    started = True
                elif kind == "message_stop":
                    require(last is not None)
                    stopped = True
                elif kind == "message_delta" and event["delta"].get("stop_reason"):
                    require(started and not collector.active and last is None)
                    last = event
                elif kind != "ping":
                    require(started and last is None)
                    collector.event(event)
            if last is None:
                yield frame
            else:
                size += len(frame)
                require(size <= MAX_FRAME)
                tail.append(frame)
        # Release the upstream concurrency slot before submitting direct reviews.
        release()
        require(last is not None and stopped and not collector.active)
        if await self.annotate(last["delta"], collector.calls):
            tail[0] = replace_data(tail[0], last)
        for frame in tail:
            yield frame

    async def guarded_stream(self, chunks, release):
        try:
            async for frame in self.stream(chunks, release):
                yield frame
        except (
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            RecursionError,
        ):
            self.failed = True
            yield b'event: error\ndata: {"type":"error","error":{"type":"gateway_error","message":"Safety review could not verify this message"}}\n\n'
