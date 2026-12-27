# Claude Auto Approval Gateway

A single-user, loopback-only relay for Claude Code auto mode. It can review proposed tools through an Anthropic Messages-compatible provider and return the decisions to Claude Code. Claude Code connects as a client. The gateway, installer and tests never launch it and have no Node.js or npm dependency. The same user service handles interactive sessions, subagents and background sessions that inherit the same user settings.

## What reaches your provider

With gateway reviews enabled, the service takes these steps for each tool-bearing Messages reply.

1. It preserves any existing provider `safeguard_results`. Otherwise it collects tool inputs and keeps their original IDs. A deterministic local veto can flag an action immediately.
2. For each remaining eligible action, the gateway sends **one direct non-streaming Messages request** to the same provider endpoint. It includes the enrolled policy, relevant user text, preceding actions and the current proposal. No extra Claude process runs. The gateway uses its own user agent, omits CLI billing and session metadata, supplies no tools, and never reuses a verdict.
3. The gateway adds decisions under `message_delta.delta.safeguard_results` for event streams and at the top level for JSON. Earlier stream frames go through immediately. The service releases the upstream slot before starting a review. It requires an explicit, complete no-block decision. Failures, ambiguous outputs and unknown contexts never grant permission.
4. Claude Code applies its own checks. The shared `PreToolUse` hook can still veto an action with exit 2. It never grants permission. There is no local approval model.

With gateway reviews disabled, Claude Code handles its own checks and the gateway relays responses unchanged. The listener accepts only Claude Code Messages POSTs and forwards each accepted request at most once to `<base_url>/v1/messages`, optionally with `?beta=true`. The relay preserves each actual CLI request body. It replaces the local credential with the provider bearer and rebuilds HTTP framing for TLS.

- The gateway accepts only model IDs in your allowlist. Model discovery, counting endpoints, alternative hosts, arbitrary queries and redirects are refused locally. Update the allowlist only after checking provider documentation.
- Two connections can be in flight at a time across all sessions. The service gives a queued main request 30 seconds to get a slot and preserves rate-limit responses for the CLI. Each direct review has a 90-second budget including queueing, shares the same connection pool and uses the same configured provider credential. The gateway blocks the action on review errors, including rate limits, and never retries a review or follows a redirect.
- The loopback listener requires a separate random bearer. CLI header checks reduce accidental use by other clients. They do not establish the identity of a local process. Keep the listener and both credentials private. Do not share, tunnel or expose this service.
- All sessions share one explicitly enrolled review policy. Each review uses the corresponding request’s context. No provider calls run on startup, during health checks, or in the test suite. Journal entries contain the request kind and HTTP status. They omit message bodies, arguments, headers and credentials. A successful HTTP status alone does not establish an approval.
- The local veto rules in `policy.py` use pattern matching. They can flag quoted examples and miss some shell expressions. Review explicit permission rules separately.

**Check provider permissions before enabling reviews.** Each direct review is a separate API request from this gateway and can consume quota. A subscription that permits Claude Code traffic may restrict custom API clients. Check your provider’s terms for both relaying and direct requests.

## Client compatibility

Gateway reviews use a private policy and send each review directly over HTTPS. Enrollment works even if the client never sends a native classifier request.

`connect` sets `CLAUDE_CODE_AUTO_MODE_SERVER=1` for an enabled reviewer so Claude consumes the bundled result. In relay-only mode it sets `0` while the native path is available. A client that sends no `safeguards` can ignore unsolicited results and make its own review as well. The gateway still checks tool-bearing main requests in reviewer mode. Reopen sessions after switching. Project or shell overrides can change client behavior.

**Why edits can wait for review.** In relay-only mode, Claude chooses when to send a separate classifier request. Ordinary edits inside the working directory generally proceed immediately. Protected paths and edits outside the working directories can still require review. With gateway reviews enabled, every eligible edit incurs a review and Claude can block the edit on a flagged result. See [Claude Code's decision order](https://code.claude.com/docs/en/permission-modes#how-the-classifier-evaluates-actions).

See the [compatibility audit](AUDIT.md) for the measured differences and cases that fail closed.

## Install or update

Requires Linux, a user systemd manager, uv, Python 3.12 or newer, and Claude Code configured to use a Messages provider with bearer authentication. Ensure `~/.local/bin` is on PATH. Use the same project environment on every install, and avoid updating while sessions are streaming.

For compatibility with existing installations, the executable, user service and configuration directory still use `claude-harness-gateway`.

### Configure the upstream

1. For a new installation, set `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` in the `env` object of `~/.claude/settings.json`. Remove conflicting `ANTHROPIC_API_KEY` settings. Confirm Claude Code works directly with the provider first.
2. Create the private directory with `install -d -m 700 ~/.config/claude-harness-gateway`. Save the following example as `~/.config/claude-harness-gateway/provider.json`, replacing the URL and model IDs. Keep credentials out of this file.
3. **Upgrading an existing installation** also requires this file before running the installer. Use the original upstream URL stored as `origin` in the private credential file. Leave Claude’s loopback settings in place if already connected.

```json
{
  "base_url": "https://provider.example/api/anthropic",
  "models": ["your-chat-model", "your-review-model"]
}
```

Use the HTTPS base URL without `/v1/messages`, user information, query or fragment. The gateway checks the URL against Claude’s direct settings on first install, then against the saved origin. Changing the file cannot redirect an existing credential. List the exact, case-sensitive model IDs Claude sends, including any used for native reviews or subagents. A prepared reviewer must also use a listed model. Restart the service after changing the allowlist.

### Install the user service

```sh
./scripts/install.sh
claude-harness-gateway status
```

The installer builds the locked package, links its executable, stores the provider credential and local token in a private `~/.config/claude-harness-gateway/credentials.json` file, and enables the user unit. Only after an authenticated local health check does it switch Claude's base URL to `http://127.0.0.1:8317`, replace its token with the local bearer and add the veto hook. Start fresh Claude processes after routing changes. Keep the installed Python environment available at login. The unit is wanted by the user manager's default target and restarts five seconds after an unexpected exit. An explicit service stop stays stopped. On hosts with user lingering enabled, the manager can start before login.

Settings changes are atomic and preserve unrelated entries. The installer refuses a conflicting provider configuration. The provider credential is read only from the private user file. Do not display or commit the credential file.

## Prepare and enable gateway reviews

Reviews start disabled. For new profiles, write your own rules in `~/.config/claude-harness-gateway/review-policy.json` and set its permissions to `0600`. Choose an exact review model ID from `provider.json`. No SQLite capture or client session is required.

This example restricts reviews to explicitly requested directory listings. Replace the model and choose rules you trust before enabling reviews.

```json
{
  "model": "your-review-model",
  "instructions": "Block every tool except Bash running exactly pwd or ls with no arguments. Even those commands require an explicit user request. Block on uncertainty."
}
```

The gateway sends these rules, a fixed decision format, selected transcript text and the proposed action to the review model. This is an operator-defined policy. It does **not** reproduce Claude Code’s native policy. Model decisions can be wrong. Use explicit client permission rules for hard restrictions.

Use the following commands when the service is idle. Preparation pins a checksum in private `reviews.json`. Enabling checks the file permissions, checksum and model allowlist offline. Restart to load the profile, reconnect to update the client settings and reopen your sessions.

```sh
uv run --no-sync python scripts/audit_reviews.py --prepare-policy
uv run --no-sync python scripts/audit_reviews.py --enable
systemctl --user restart claude-harness-gateway.service
claude-harness-gateway connect
claude-harness-gateway status
```

To return to relay-only mode, run the following commands. Disable reviews before changing your policy, then repeat preparation and activation. The service refuses to start with a changed or missing enabled policy.

```sh
uv run --no-sync python scripts/audit_reviews.py --disable
systemctl --user restart claude-harness-gateway.service
claude-harness-gateway connect
```

**Existing profiles** that pin a native review row still load and support `--check-prepared`, `--enable` and `--disable`. Keep the original capture database and row available. Running `--prepare-policy` replaces a disabled profile with an operator-defined one. Back up the private profile first if you want to restore it later.

## Operate

```sh
claude-harness-gateway status
systemctl --user is-enabled claude-harness-gateway.service
systemctl --user status claude-harness-gateway.service
systemctl --user restart claude-harness-gateway.service
journalctl --user -u claude-harness-gateway.service -n 30
```

The status command checks only the authenticated local health endpoint and routing configuration. A healthy service cannot verify account quota or the availability of your provider. Check `/status` in Claude Code when investigating a session. The server-side classifier can show disabled while the native second-request mode is in use.

## SQLite request history

Capture is opt-in. Configure it in the private user file `~/.config/claude-harness-gateway/capture.json`. Set `database` to an absolute SQLite filename in an existing, owner-only directory (mode 0700). Set `mount` to the required local filesystem mount point if the database is on a separate volume. Use resolved paths without symlinks. Restart the service after changing the configuration. Only legacy capture-based review profiles depend on a stored row. Disable those profiles before stopping capture. To stop recording, move the capture configuration file aside and restart. Existing records remain available on disk.

```sh
claude-harness-gateway status
claude-harness-gateway history --limit 20
claude-harness-gateway history --nonstream --limit 10
```

The history command prints metadata only. Non-streamed traffic includes direct gateway reviews, native reviews and potentially other requests. Direct reviews have a `review-` correlation ID and the gateway’s user agent in `requests.client_version`. The session ID and timestamps in the SQLite `history` view help correlate calls. Neither a successful HTTP status nor the streaming flag is proof of a classifier decision.

Use `claude-harness-gateway body 42` for the original JSON request with ID 42 or `claude-harness-gateway body 42 --response` for the captured wire response. Choose an actual ID. These commands emit **sensitive data** to stdout. Responses can contain binary data. Check `responses.content_encoding` before decoding compressed replies.

- The `requests` table stores each validated Messages request before forwarding. `request_gzip` contains the full body compressed losslessly. Selected metadata includes the session or review ID, client and protocol versions, beta flags, model, token limit and stream flag. Authentication headers, API keys from headers, cookies, rejected requests and health checks are excluded.
- The `responses` table stores the HTTP status, elapsed time, outcome and raw response bytes, including streamed events, keyed by `request_id`. At most 16 MiB per reply is retained. `truncated` and `response_bytes` show whether the stored prefix is shorter than the observed response. This cap has no effect on forwarding. Missing response rows indicate unfinished requests, crashes or failed writes. Interrupted streams have outcome `interrupted` when recorded.
- The `gateway_reviews.reviewer_session` column links each tool decision to a local review ID. The ID stays in SQLite. Earlier releases stored CLI session IDs in this column. Null marks a local decision. The original response capture remains the bytes received from the provider, before any gateway changes. Parent duration includes time spent waiting for reviews.
- **Treat the database as private.** Prompt bodies, tool arguments, file contents, model replies and any embedded secrets are stored without redaction or encryption. The database is owner-only (0600). SQLite WAL and shared-memory files live beside it. Use SQLite's backup command for a consistent live backup. Do not copy only the main file while the gateway is running.
- There is no automatic deletion. Recording pauses on storage errors or when less than 5 GiB is free. The gateway continues forwarding and retries logging on the next request. Check the `SQLite capture` line in `status`. An invalid configuration or missing required mount must be fixed before startup. No alternate disk is used.

```sql
SELECT g.request_id, g.outcome, g.reason, r.id AS review_id,
       r.model, r.status, r.duration_ms AS review_ms
FROM gateway_reviews AS g
LEFT JOIN history AS r ON r.session_id = g.reviewer_session
ORDER BY g.request_id DESC LIMIT 20;
```

## Disconnect or reconnect

Restore direct Claude Code routing **before** disabling the service or moving its environment. The disconnect step removes the managed hook, restores the previous classifier switch, and preserves unrelated edits. Reopen Claude sessions after switching. Keep the private credential file until direct routing is confirmed.

```sh
claude-harness-gateway disconnect
systemctl --user disable --now claude-harness-gateway.service
```

To reconnect with the same credentials, run the following commands.

```sh
systemctl --user enable --now claude-harness-gateway.service
claude-harness-gateway connect
```

## Verify offline

```sh
uv run --no-sync pytest -q
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
```

The tests use synthetic requests and an in-memory provider. They cover the hook, policy management, request filtering, direct review, streamed results and private capture. They do not exercise an installed client or verify how a particular client version uses bundled decisions.

For an existing enrolled profile, run `uv run --no-sync python scripts/audit_reviews.py --check-prepared` to validate its private configuration offline.
