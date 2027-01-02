# Claude Auto Approval Gateway

This local proxy connects Claude Code in auto mode to your Messages API provider. It lets you block risky tool calls locally and choose who asks a model to review an action.

**The default is Claude Code’s own review process plus a local veto.** Both can be active when the status command says `Gateway reviews: disabled`.

[Install](#install) · [Check your mode](#check-your-mode) · [Enable gateway reviews](#enable-gateway-reviews) · [Disconnect](#disconnect)

## Who reviews a tool call?

| Check | Who starts it? | Who evaluates the action? |
| --- | --- | --- |
| **Native review** | Claude Code, when it needs a check | Your provider’s model, using Claude Code’s review instructions |
| **Gateway review** | The gateway, if you enable it | Your provider’s model, using your review policy |
| **Local veto** | Claude Code runs a hook before tool use | Rules on your machine. No model call. |

The local hook **can only block**. If it finds no match, Claude Code still applies its own permissions. Even a favorable model review doesn’t guarantee that a tool will run.

### What happens when Claude edits a file?

Suppose you ask Claude to fix a typo in `README.md`.

- **With gateway reviews off**, Claude Code may make the edit immediately. If it wants a safety check, it sends its own review request through the gateway.
- **With gateway reviews on**, the gateway asks the model to review the proposed edit and sends the verdict back with it. Even a small edit can cost an extra model call.
- **In either mode**, if the proposed edit targets `.ssh/config` instead, the local hook blocks it. See the [local rules](src/claude_harness_gateway/policy.py) for other matches.

### What happens to the system prompt?

The gateway forwards the original request body **unchanged**, including the system prompt. This also applies to native review requests from Claude Code.

A gateway review is a separate request to the same provider. It uses its own system prompt built from your policy and instructions for returning a verdict.

The reviewer sees selected user messages, prior actions and the proposed tool input. It doesn’t receive the main system prompt, tool output bodies or internal reasoning.

## Check your mode

Run the installed command to see how your sessions are routed.

```sh
claude-harness-gateway status
```

A fresh install normally shows these lines.

```text
Listener ready at http://127.0.0.1:8317 | Claude routing: gateway | veto hook: True
SQLite capture: disabled
Read-only forwarding: none
Gateway reviews: disabled | Claude server check setting: 0
```

- **`Claude routing: gateway`** means Claude Code sends requests through the local proxy.
- **`veto hook: True`** means the local blocking hook is in Claude Code’s settings.
- **`Gateway reviews: disabled`** means the proxy makes no review calls of its own. With the server check setting at `0`, Claude Code can still send its own review requests.
- **`SQLite capture`** controls recording independently of review mode.
- **`Read-only forwarding`** lists extra read-only provider endpoints the gateway relays for local tools. `none` means only Messages pass through.

With gateway reviews enabled, expect `Claude server check setting: 1` and `Review transport: direct`. The setting asks Claude Code to use the result attached by the gateway. Some clients may still send a separate native review.

See [how to tell who sent a review](OPERATIONS.md#identify-review-requests).

## Install

You need Linux with a systemd user service manager, Python 3.12+, uv and Claude Code already working with a Messages-compatible HTTPS provider. The gateway never launches Claude Code and needs no Node.js or npm installation.

### 1. Check your Claude Code settings

In `~/.claude/settings.json`, check that `env` contains `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN`. A conflicting `ANTHROPIC_API_KEY` will prevent installation.

Already running an older version? Follow the [update instructions](OPERATIONS.md#update-the-gateway) to keep your existing credentials and review policy.

### 2. Choose the provider and models

```sh
install -d -m 700 ~/.config/claude-harness-gateway
```

Save the following as `~/.config/claude-harness-gateway/provider.json`. Replace the examples with your provider’s HTTPS base URL and exact model IDs.

```json
{
  "base_url": "https://provider.example/api/anthropic",
  "models": ["your-chat-model", "your-review-model"]
}
```

Use the same base URL as Claude Code, without `/v1/messages`. Include every model used by chat, reviews and subagents. Keep tokens out of this file.

### 3. Relay extra read-only endpoints (optional)

Local tools may need a provider endpoint outside the Messages API — for example the z.ai coding-plan usage dashboard that agentquota reads for plan quota. Save the absolute paths to relay as `~/.config/claude-harness-gateway/forward.json`, and keep the file private.

```json
{
  "read": ["/api/monitor/usage/quota/limit"]
}
```

The gateway answers authenticated `GET` requests on these paths by requesting the same path from your provider's host and passing the reply through unchanged. The path is absolute on that host, so include any API prefix in the path itself. Query strings and request bodies are never forwarded, and the upstream credential only ever reaches the provider host. Remove the file to stop forwarding, then restart the service.

### 4. Start the service

Run these commands from the repository root with `~/.local/bin` on your `PATH`.

```sh
./scripts/install.sh
claude-harness-gateway status
```

The installer saves the provider token in a private `credentials.json` file and starts a service on `127.0.0.1:8317`. After a local health check, it switches Claude Code to the proxy, gives it a separate local token and installs the veto hook.

**Reopen Claude Code and select auto mode.** You can stop here if you want Claude Code to handle reviews.

## Enable gateway reviews

Choose this option if you want the gateway to check eligible tools against rules you write. Each review can add latency and use provider quota. Check that your provider permits direct API requests from the gateway.

Save your rules in `~/.config/claude-harness-gateway/review-policy.json`. Choose a model listed in `provider.json`. This example asks the reviewer to allow only two commands.

```json
{
  "model": "your-review-model",
  "instructions": "Block every tool except Bash running exactly pwd or ls with no arguments. Require an explicit user request even for those commands. Block on uncertainty."
}
```

Choose rules appropriate for your work. Models can make mistakes. Keep hard restrictions in Claude Code’s permission settings.

Run the following from the repository root when the service is idle.

```sh
chmod 600 ~/.config/claude-harness-gateway/review-policy.json
uv run --no-sync python scripts/audit_reviews.py --prepare-policy
uv run --no-sync python scripts/audit_reviews.py --enable
systemctl --user restart claude-harness-gateway.service
claude-harness-gateway connect
claude-harness-gateway status
```

Reopen Claude Code. The gateway preserves any review result your provider already supplied. Otherwise, it checks local rules first and sends one review request per remaining eligible action. A timeout, rate limit or unclear answer flags the action.

### Turn gateway reviews off

```sh
uv run --no-sync python scripts/audit_reviews.py --disable
systemctl --user restart claude-harness-gateway.service
claude-harness-gateway connect
```

Reopen Claude Code. The proxy and veto hook stay active. To change your policy, disable reviews first, edit the file, then repeat the enable steps.

## Disconnect

Restore direct routing **before** stopping the service. This also removes the managed veto hook and restores the previous server check setting.

```sh
claude-harness-gateway disconnect
systemctl --user disable --now claude-harness-gateway.service
```

Reopen Claude Code after disconnecting.

## Further reading

- [Operations guide](OPERATIONS.md) — updates, troubleshooting, request history and privacy
- [Compatibility audit](AUDIT.md) — how a tested Claude Code version handled reviews
- [Run the offline tests](OPERATIONS.md#verify-offline)
