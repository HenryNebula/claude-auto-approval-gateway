# Gateway operations

[Back to the README](README.md) · [Identify review requests](#identify-review-requests) · [SQLite capture](#sqlite-capture) · [Verify offline](#verify-offline)

## Check the service

```sh
claude-harness-gateway status
systemctl --user is-enabled claude-harness-gateway.service
systemctl --user status claude-harness-gateway.service
journalctl --user -u claude-harness-gateway.service -n 30
```

`status` checks the local listener and Claude Code settings. It makes no request to your provider, so it cannot verify your account, quota or model availability.

The service starts with the systemd user manager and restarts five seconds after an unexpected exit. If you stop it manually, it stays stopped for that session.

| Symptom | What to check |
| --- | --- |
| Claude Code cannot connect | Check that the service is running and the installed Python environment still exists. If the service is stopped, [reconnect](#reconnect). |
| The gateway rejects a model | Check the exact model ID in `provider.json`, including capitalization. Restart the service after updating the list. |
| A local tool gets 404 for a read-only endpoint through the gateway | Check that the exact absolute path is listed in `forward.json`, then restart the service. |
| Gateway reviews are enabled but the server check setting is `0` | Run `claude-harness-gateway connect` and reopen Claude Code. Check for shell or project settings that override `CLAUDE_CODE_AUTO_MODE_SERVER`. |
| Startup fails after a policy change | Disable reviews, prepare the updated policy and enable it again using the [review setup steps](README.md#enable-gateway-reviews). |
| SQLite capture is degraded | Check free space, file ownership and the database mount. Requests can continue while recording is paused. |

## Identify review requests

In the default mode, Claude Code can request a safety review itself. The gateway forwards it as an ordinary Messages request. The local veto hook never sends a request.

When gateway reviews are enabled, `connect` sets `CLAUDE_CODE_AUTO_MODE_SERVER=1` in Claude Code’s user settings. Shell or project overrides may change the effective value. A compatible client can use the verdict in `safeguard_results`. A client that ignores the verdict may also send a native review. With gateway reviews disabled, `connect` sets the flag to `0`. See the [client compatibility results](AUDIT.md#flag-behavior).

If you already have [SQLite capture](#sqlite-capture) enabled, start with the request metadata.

```sh
claude-harness-gateway history --limit 20
claude-harness-gateway history --nonstream --limit 10
```

| Evidence | What it means |
| --- | --- |
| A `review-` session ID and gateway user agent | The gateway sent a direct review request. |
| A Claude Code user agent and the same session ID as a main request | Claude Code sent the request. It could be a native review or another client operation. |
| A `gateway_reviews` row with a null `reviewer_session` | The gateway made a local decision without a model call. The standalone veto hook does not write these rows. |

A non-streaming request alone cannot identify a review. An HTTP 200 alone cannot tell you whether the action was allowed.

Run this query against the capture database to match gateway decisions to provider requests. An empty result is normal when only Claude Code sends reviews.

```sql
SELECT g.request_id, g.tool_id, g.outcome, g.reason,
       r.id AS review_id, r.model, r.status, r.duration_ms AS review_ms
FROM gateway_reviews AS g
LEFT JOIN history AS r ON r.session_id = g.reviewer_session
ORDER BY g.request_id DESC LIMIT 20;
```

## Update the gateway

Wait for active requests to finish. Run `./scripts/install.sh` from the repository root using the same Python environment as the original install. Keep that environment available at login.

If you already use the local proxy, leave Claude Code’s loopback settings in place. For `provider.json`, use the original HTTPS URL saved as `origin` in the private `credentials.json`. The gateway refuses to send an existing credential to a different URL.

### Review profiles

Preparing a policy stores its checksum in `reviews.json`. The gateway checks it at startup and refuses to use a changed policy. Validate the saved profile without contacting the provider with the following command.

```sh
uv run --no-sync python scripts/audit_reviews.py --check-prepared
```

**Legacy profiles** reuse the policy and identity instructions from a previously recorded native review. They omit the original billing block. Keep the private database and original row available while that profile is enabled.

The `--enable` and `--disable` commands still work with a legacy profile. Running `--prepare-policy` replaces a disabled profile with your own rules. Back up `reviews.json` first if you plan to restore the previous profile. New profiles work without SQLite.

## Reconnect

```sh
systemctl --user enable --now claude-harness-gateway.service
claude-harness-gateway connect
claude-harness-gateway status
```

Reopen Claude Code. Keep `credentials.json` private and available until you have verified [direct routing](README.md#disconnect).

## SQLite capture

**Recording is off by default.** If you enable it, the database can contain prompts, system instructions, file contents, tool arguments, replies and embedded secrets. It is unencrypted and has no automatic deletion. Authentication headers and cookies are excluded.

1. Choose a directory you own with permissions `0700`. It must already exist.
2. Save the following example as `~/.config/claude-harness-gateway/capture.json`. Replace the path with an absolute filename. Use a resolved path without symlinks.
3. If the database is on a separate volume, add a `mount` field containing its absolute mount point. The service refuses to start if that mount is unavailable.

```json
{
  "database": "/absolute/path/to/private-directory/history.sqlite3"
}
```

```sh
systemctl --user restart claude-harness-gateway.service
claude-harness-gateway status
```

Recording pauses on storage errors or when free space falls below 5 GiB. The gateway retries recording on the next request. It never switches disks automatically.

To stop recording, first disable any legacy review profile that depends on the database. Move `capture.json` aside and restart the service. Existing records stay on disk.

### Inspect or back up records

Use `history` for metadata. The following commands write sensitive bodies to standard output. Replace `42` with an actual request ID. The response can contain binary or compressed data.

```sh
claude-harness-gateway body 42
claude-harness-gateway body 42 --response
```

- `requests.request_gzip` stores the full validated request body. Rejected requests and health checks are excluded.
- `responses.response_body` stores up to 16 MiB of the original provider reply, before the gateway adds any verdicts. Check `content_encoding`, `truncated` and `response_bytes` before interpreting it. The limit affects storage only.
- A missing response row can mean a request is in progress, the process stopped or a write failed. The main request duration includes any wait for gateway reviews.
- `gateway_reviews.reviewer_session` links tool decisions to review requests. Older records can contain CLI session IDs.

SQLite keeps write-ahead log and shared-memory files beside the owner-only database. Use SQLite’s backup command for a consistent copy while recording is active.

## Network and privacy limits

- Keep the listener on loopback. Never share the local token or expose the port through a tunnel. Client headers alone cannot establish the identity of a local process.
- The gateway accepts Claude Code Messages POSTs to `/v1/messages` with an optional `?beta=true`. It rejects redirects, other query strings and unsupported endpoints, including model discovery and token counting.
- Read-only exception: each path listed in the optional `~/.config/claude-harness-gateway/forward.json` (for example `{"read": ["/api/monitor/usage/quota/limit"]}`) answers authenticated `GET` requests by requesting the same path from the provider host with the upstream credential and passing the reply through unchanged, so local tools can use the local token. The path is absolute on the provider host, so include any API prefix. No body, no query strings, no other paths, the same two-connection limit as Messages, and the credential only ever reaches the provider host.
- Two provider connections are available across all sessions. A main request can wait 30 seconds for a slot. A direct review has 90 seconds including queue time. It uses the same provider credential and makes no automatic retries.
- The gateway preserves existing provider verdicts. It adds its own results to `message_delta.delta.safeguard_results` for streams or to the top-level `safeguard_results` for JSON. A missing or ambiguous model verdict cannot grant permission.
- Pattern matching can catch quoted examples and miss some shell expressions. The [local rules](src/claude_harness_gateway/policy.py) cover selected shell commands and protected file edits.

## Verify offline

From the repository root, run the following after installing the project dependencies.

```sh
uv run --no-sync pytest -q
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
```

Tests use synthetic requests and an in-memory provider. They cover the veto hook, policy management, request filtering, direct review, streaming and capture. They do not launch Claude Code or test how your client version uses verdicts.

Capture tests write real SQLite databases under pytest's temporary root, and capture refuses to record on volumes with less than 5 GiB free. If your default temp directory sits on a nearly full disk, those tests fail with `no such table` errors — relocate the root by setting `PYTEST_DEBUG_TEMPROOT` to a roomier volume. That variable is machine-local, so it belongs in `.envrc` or your private settings, not in this repository.
