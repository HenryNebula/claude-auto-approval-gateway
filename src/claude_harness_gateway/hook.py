"""Local veto-only PreToolUse hook. Never send tool inputs to another process."""

import json
import sys

from .policy import hard_block


def run() -> int:
    try:
        data = json.load(sys.stdin)
        name, args = data["tool_name"], data["tool_input"]
        if not isinstance(name, str) or not name or not isinstance(args, dict):
            raise ValueError
        reason = hard_block(name, args)
    except (KeyError, TypeError, ValueError, RecursionError):
        reason = "Invalid PreToolUse request"
    if reason:
        print("claude-harness-gateway: " + reason, file=sys.stderr)
        return 2
    # Empty stdout leaves Claude's own permission and classifier checks intact.
    return 0
