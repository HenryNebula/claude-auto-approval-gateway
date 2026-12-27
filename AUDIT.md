# Claude Code safety review compatibility

The live test used Claude Code 2.1.358 with one Messages-compatible provider. Results may differ with other providers, models or client versions.

These observations describe a historical test of a capture-based profile. Current offline tests run entirely in Python. They do not launch Claude Code or verify client behavior. New profiles use operator-supplied rules and have no native policy comparison.

## What worked

The gateway sent the classifier request itself. A controlled native Bash request supplied two static policy blocks, four delimiters and the cache annotations. The gateway fills the remaining two text blocks with the current transcript and proposed action. It sends one non-streaming Messages POST per eligible action to the same Messages endpoint as the main CLI request.

The live test used one ordinary Claude Code session. The provider returned a tool proposal without `safeguard_results`. The direct review returned `<block>no` with `stop_reason=end_turn` and no closing tag, exactly as observed in the saved native response. The gateway added the matching verdict and Claude ran the scratch command. SQLite recorded the proposal, one direct review and a successful follow-up with the original tool ID. All three received HTTP 200. The review took 1.204 seconds in this single test. No CLI fallback or recursive review occurred.

| Property | Native classifier | Gateway reviewer |
| --- | --- | --- |
| Model and output limit | Configured model, 2,112 tokens | Same in the deployed test |
| Policy and identity instructions | Two text blocks after the billing block | Same two text blocks and cache annotations |
| Input | Six text blocks with two dynamic values | Matched all six tested first-turn Bash variants |
| Response mode | Non-streaming, stop sequence `</block>` | Same |
| Tools, thinking and output configuration | Omitted | Omitted |
| Session identity | Claude client headers, billing block and metadata | Gateway user agent, no CLI attribution or session fields |
| Decision | Claude interprets the answer | Accepts only one complete, explicit no-block answer |

The historical comparison checked the complete parsed JSON after removing only Claude’s billing block and session metadata. It covered cache markers, block boundaries, stop strings, generation fields and the exact dynamic text. The HTTP sender, request headers and wire encoding remain distinguishable. The local correlation ID used for SQLite stays on the gateway.

## Flag behavior

The following results used the real CLI with a local mock provider. Each combination was tested with a positive and a negative decision. The fixture denied native fallback requests on the same Messages route, making ignored positive results observable.

| Server check setting | Experimental betas disabled | Bundled verdict consumed | Additional native request |
| --- | --- | --- | --- |
| `1` | No | Yes | No |
| Unset | No | Yes | No |
| `0` | No | No | Yes |
| Unset | Yes | No | Yes |
| `1` | Yes | Yes | No |

The gateway can supply a result without the flag. The CLI determines whether to use it. Keep server checks enabled for this configuration. The [gateway protocol](https://code.claude.com/docs/en/llm-gateway-protocol#debug-auto-mode-checks) describes the expected beta, request context, response placement and ID matching.

## Limits and tests

- With server checks disabled, the installed Claude Code 2.1.358 read and edited a scratch Python file inside the working directory without a classifier request. The same edit outside the working directory triggered a native request. The fixture refused that request and verified that the outside file stayed unchanged.
- The historical comparison covered a first-turn Bash action, changed digits, Unicode, multiple lines, quoted XML-like text and backslashes. The installed CLI’s classifier produced matching policy and input texts for these cases. Real decisions can still vary between identical prompts.
- Observed custom auto-mode instructions change the policy. The captured profile used default rules. When the request reports custom rules, an unsupported context version, a different user, a restricted or remote session, or missing usable user context, the gateway flags the action. Requests without context cannot convey every session-specific rule.
- Selected user text and preceding actions are reconstructed from Messages. Tool output bodies, images and internal reasoning are excluded. Previous refusals, parallel tools, compaction, project instructions, non-shell tools and multi-turn histories can differ from Claude’s internal transcript. A gateway also sees proposals that Claude may have resolved locally, so it can request more reviews than the native client.
- The deterministic rules have priority over a new model review. A quoted example or shell comment can trigger a pattern. Existing provider verdicts are preserved. The gateway does not interpret HTTP success alone as permission.
- The reviewer has a 90-second timeout including queueing. The reviewer requires a complete assistant message from the enrolled model, with one text block containing only `<block>no` or `<block>no</block>`. The tested model sometimes returned one leading `thinking` block. The parser checks its structure and reads the verdict only from the final text block. It rejects additional blocks and records explicit denials separately from unrecognized decisions. It accepts `end_turn` or the configured stop sequence. Invalid, incomplete or oversized responses (over 2 MiB on the wire or decoded) cannot authorize a tool. There is no automatic second-stage appeal or alternate model on review failure. Unknown inputs fail closed. The gateway limits a proposed action to 256 KiB, transcript text to 512 KiB and a response to 32 tool blocks. Invalid streams, duplicate IDs and incomplete arguments cannot synthesize approval.
- Two parallel Claude sessions were tested against a single upstream slot. Releasing that slot before waiting for a reviewer prevents circular waits. A mixed batch also verified that an out-of-order approval, a denial, an HTTP 429 and a local veto stayed attached to their own tool IDs. SQLite stores provider bytes and derived decisions separately.
- The tested profile pinned a local capture. Current profiles pin user-provided rules. Neither profile type automatically changes when a client updates. The [offline checks](OPERATIONS.md#verify-offline) verify gateway behavior and profile integrity. Check that your provider permits direct review requests before enabling them.
