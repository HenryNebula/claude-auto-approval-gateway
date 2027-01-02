"""Relay genuine Claude Code Messages, optionally checking proposed actions,
plus operator-configured read-only provider endpoints."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .capture import Capture, Exchange

MESSAGES = "/v1/messages"
LOCAL = "http://127.0.0.1:8317"
MAX_BYTES = 64 * 1024 * 1024
# Rebuild framing and authentication. Copy the CLI's values for other protocol headers.
REQUEST_FIELDS = {
    b"accept",
    b"accept-encoding",
    b"content-type",
    b"user-agent",
    b"x-app",
    b"x-client-request-id",
    b"anthropic-beta",
    b"anthropic-version",
    b"anthropic-dangerous-direct-browser-access",
}
RESPONSE_FIELDS = {
    b"content-type",
    b"content-encoding",
    b"request-id",
    b"x-request-id",
    b"retry-after",
    b"cache-control",
    b"anthropic-version",
}


@dataclass(frozen=True)
class Provider:
    """One operator-selected HTTPS endpoint and exact model IDs."""

    base_url: str
    models: frozenset[str]

    def __post_init__(self):
        if not isinstance(self.base_url, str) or not re.fullmatch(
            r"https://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9._~-]+)*", self.base_url
        ):
            raise ValueError("Expected an HTTPS provider base URL")
        try:
            url = httpx.URL(self.base_url)
        except httpx.InvalidURL as exc:
            raise ValueError("Invalid provider URL") from exc
        if (
            not url.host
            or url.port == 0
            or (url.port or 443) > 65535
            or any(part in (".", "..") for part in self.base_url.split("/"))
        ):
            raise ValueError("Invalid provider URL")
        if (
            not isinstance(self.models, frozenset)
            or not self.models
            or any(
                not isinstance(model, str) or not re.fullmatch(r"[!-~]+", model)
                for model in self.models
            )
        ):
            raise ValueError("Expected a nonempty model allowlist")


def problem(code: int, message: str) -> JSONResponse:
    return JSONResponse(
        {"type": "error", "error": {"type": "gateway_error", "message": message}},
        status_code=code,
    )


def unique_fields(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def checked_read_path(value) -> str:
    """Validate one operator-configured read-only path.

    Absolute and segment-strict, never overlapping the gateway's own routes.
    Like MESSAGES, a forwarded path is a fixed literal once configured: the
    upstream path is never derived from Host, absolute URLs, or user input.
    """
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*", value)
        or any(part in (".", "..") for part in value.split("/"))
        or value in (MESSAGES, "/healthz")
    ):
        raise ValueError("Expected a distinct absolute read path")
    return value


def gateway(
    upstream_token: str,
    local_token: str,
    *,
    provider: Provider,
    transport=None,
    concurrency: int = 2,
    capture: Capture | None = None,
    review_policy=None,
    read_paths: frozenset[str] = frozenset(),
) -> Starlette:
    if not local_token or not upstream_token or local_token == upstream_token:
        raise ValueError("Expected two distinct credentials")
    reads = frozenset(checked_read_path(path) for path in read_paths)
    # Host root of the Messages base URL: forwarded read paths join the
    # provider host, not its API path prefix.
    base = httpx.URL(provider.base_url)
    origin = (
        f"{base.scheme}://{base.host}:{base.port}"
        if base.port
        else f"{base.scheme}://{base.host}"
    )

    @asynccontextmanager
    async def lifespan(app):
        app.state.slots = asyncio.Semaphore(concurrency)
        async with httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(3000, connect=15, pool=15, write=120),
            trust_env=False,
            follow_redirects=False,
        ) as client:
            app.state.client = client
            app.state.reviewer = None
            if review_policy is not None:
                from .review import MessagesReviewer

                app.state.reviewer = MessagesReviewer(
                    review_policy,
                    client,
                    app.state.slots,
                    upstream_token,
                    capture,
                    provider=provider,
                )
            if capture:
                await capture.open()
            try:
                yield
            finally:
                if capture:
                    await asyncio.to_thread(capture.close)

    def authorized(request: Request) -> bool:
        auth = request.headers.getlist("authorization")
        return len(auth) == 1 and secrets.compare_digest(
            auth[0].encode(), ("Bearer " + local_token).encode()
        )

    async def health(request: Request) -> Response:
        # Local readiness check. A health check must never touch the provider.
        if not authorized(request):
            return Response(status_code=401)
        info = {"service": "claude-harness-gateway", "status": "ok"}
        if capture:
            info["capture"] = capture.state
        if request.app.state.reviewer is not None:
            info["reviews"] = "enabled"
            info["review_transport"] = "direct"
        return JSONResponse(info)

    async def read(request: Request) -> Response:
        # Operator-configured read-only pass-through: one fixed GET per path,
        # one provider connection, the upstream reply unchanged. No body, no
        # query strings, and the credential reaches only the provider host.
        if not authorized(request):
            return problem(401, "Invalid gateway credential")
        if request.scope["query_string"]:
            return problem(404, "Unsupported read path")
        client = request.app.state.client
        slots = request.app.state.slots
        try:
            await asyncio.wait_for(slots.acquire(), timeout=30)
        except TimeoutError:
            return problem(429, "Gateway concurrency limit reached")
        lease = Slot(slots)
        path = request.scope["path"]
        try:
            req = httpx.Request(
                "GET",
                origin + path,
                headers={
                    "authorization": "Bearer " + upstream_token,
                    "accept": "application/json",
                },
            )
            upstream = await client.send(req)
            status = upstream.status_code
            print(f"read {path} status={status}", flush=True)
            if 300 <= status < 400:
                return problem(502, "Upstream redirect refused")
            return Response(
                upstream.content,
                status_code=status,
                headers={
                    "content-type": upstream.headers.get(
                        "content-type", "application/json"
                    )
                },
            )
        except httpx.HTTPError:
            print("read transport_error", flush=True)
            return problem(502, "Provider connection failed")
        finally:
            lease.release()

    async def forward(request: Request) -> Response | ReleasedStream:
        headers = request.headers
        sid = headers.get("x-claude-code-session-id")
        if not authorized(request):
            return problem(401, "Invalid gateway credential")
        if not (
            headers.get("user-agent", "").startswith("claude-cli/")
            and len(headers.getlist("x-claude-code-session-id")) == 1
            and sid
            and headers.get("anthropic-version")
        ):
            return problem(403, "Expected a Claude Code session")
        query = request.scope["query_string"]
        if (
            query not in (b"", b"beta=true")
            or request.scope["raw_path"] != MESSAGES.encode()
        ):
            return problem(404, "Unsupported Messages path")
        if (
            headers.get("content-type", "").split(";")[0].lower() != "application/json"
            or "content-encoding" in headers
        ):
            return problem(415, "Expected uncompressed JSON")
        chunks = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BYTES:
                return problem(413, "Messages request too large")
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            payload = json.loads(raw, object_pairs_hook=unique_fields)
            if payload["model"] not in provider.models:
                return problem(400, "Model outside the configured allowlist")
            if not isinstance(payload["messages"], list) or not payload["messages"]:
                return problem(400, "Missing messages")
            kind = "stream" if payload.get("stream") else "nonstream"
        except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
            return problem(400, "Invalid Messages request")
        del chunks
        path = MESSAGES + ("?beta=true" if query else "")
        exchange = None
        if capture:
            exchange = await capture.start(raw, payload, headers, path)
        bridge = None
        reviewer = request.app.state.reviewer
        if reviewer is not None and ("tools" in payload or "safeguards" in payload):
            from .bridge import Bridge

            bridge = Bridge(
                reviewer, payload, ",".join(headers.getlist("anthropic-beta")), exchange
            )
        del payload
        # The upstream path never derives from Host, absolute URLs, or user input.
        url = provider.base_url + path
        fields = [
            (k, v)
            for k, v in headers.raw
            if k.lower() in REQUEST_FIELDS
            or k.lower().startswith((b"x-stainless-", b"x-claude-code-"))
        ]
        fields.append((b"authorization", b"Bearer " + upstream_token.encode("ascii")))
        client = request.app.state.client
        slots = request.app.state.slots
        try:
            await asyncio.wait_for(slots.acquire(), timeout=30)
        except TimeoutError:
            if exchange:
                await exchange.finish("queue_timeout")
            return problem(429, "Gateway concurrency limit reached")
        lease = Slot(slots)
        upstream = None
        outcome = "transport_error"
        handed_off = False
        try:
            req = httpx.Request("POST", url, content=raw, headers=fields)
            upstream = await client.send(req, stream=True)
            status = upstream.status_code
            print(f"messages kind={kind} status={status}", flush=True)
            if 300 <= status < 400:
                outcome = "redirect_refused"
                return problem(502, "Upstream redirect refused")
            output_headers = {
                k: v
                for k, v in upstream.headers.items()
                if k.encode() in RESPONSE_FIELDS or k.startswith("anthropic-ratelimit-")
            }
            if status != 200:
                bridge = None
            if bridge:
                # Capture original bytes even when the downstream reply must be decoded.
                if exchange:
                    upstream.stream = WireTap(upstream.stream, exchange)
                output_headers.pop("content-encoding", None)
                mime = (
                    upstream.headers.get("content-type", "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                if mime == "text/event-stream":
                    response = StreamingResponse(
                        bridge.guarded_stream(upstream.aiter_bytes(), lease.release),
                        headers=output_headers,
                    )
                elif mime == "application/json":
                    try:
                        body = await bridge.message(
                            upstream.aiter_bytes(), lease.release
                        )
                    except (
                        ValueError,
                        TypeError,
                        AttributeError,
                        KeyError,
                        IndexError,
                        RecursionError,
                    ):
                        outcome = "invalid_message"
                        return problem(
                            502, "Safety review could not verify this message"
                        )
                    response = Response(body, headers=output_headers)
                else:
                    outcome = "unknown_content_type"
                    return problem(502, "Unexpected Messages format")
            else:
                response = StreamingResponse(
                    upstream.aiter_raw(), status_code=status, headers=output_headers
                )
            result = ReleasedStream(response, upstream, lease, exchange, bridge)
            handed_off = True
            return result
        except httpx.HTTPError:
            print("messages transport_error", flush=True)
            return problem(502, "Provider connection failed")
        finally:
            if not handed_off:
                lease.release()
                if upstream is not None:
                    await upstream.aclose()
                if exchange:
                    await exchange.finish(outcome, upstream)

    routes = [
        Route("/healthz", health),
        Route(MESSAGES, forward, methods=["POST"]),
    ]
    routes.extend(Route(path, read, methods=["GET"]) for path in sorted(reads))
    app = Starlette(routes=routes, lifespan=lifespan)
    app.router.redirect_slashes = False
    return app


class Slot:
    """Release at most once, including disconnects during a nested review."""

    def __init__(self, slots):
        self.slots = slots

    def release(self):
        if self.slots is not None:
            self.slots.release()
            self.slots = None


class WireTap(httpx.AsyncByteStream):
    def __init__(self, stream, exchange):
        self.stream = stream
        self.exchange = exchange

    async def __aiter__(self):
        async for chunk in self.stream:
            self.exchange.append(chunk)
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


class ReleasedStream:
    """Close upstream and record the final outcome on all exit paths."""

    def __init__(
        self, response, upstream, slots, exchange: Exchange | None, bridge=None
    ):
        self.bridge = bridge
        self.exchange = exchange
        self.response = response
        self.upstream = upstream
        self.slots = slots

    async def __call__(self, scope, receive, send):
        outcome = "interrupted"

        async def observed_send(message):
            nonlocal outcome
            if not self.bridge and message["type"] == "http.response.body":
                self.exchange.append(message.get("body", b""))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                outcome = (
                    "invalid_message"
                    if self.bridge and self.bridge.failed
                    else "complete"
                )

        try:
            await self.response(
                scope, receive, observed_send if self.exchange else send
            )
        finally:
            self.slots.release()
            try:
                await self.upstream.aclose()
            finally:
                if self.exchange:
                    await self.exchange.finish(outcome, self.upstream)
