"""Manage the loopback listener and switch Claude routing without key arguments."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time


def main() -> int:
    # The synchronous hook needs neither the web stack nor the credentials.
    if sys.argv[1:] == ["hook"]:
        from .hook import run

        return run()

    import httpx

    from . import capture, config
    from .relay import LOCAL, gateway

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("prepare", "serve", "connect", "disconnect", "status", "hook"):
        commands.add_parser(name)
    history = commands.add_parser("history", help="List metadata only")
    history.add_argument("--nonstream", action="store_true")
    history.add_argument("--limit", type=int, default=20)
    show = commands.add_parser(
        "body", help="Write one sensitive request or raw response to stdout"
    )
    show.add_argument("id", type=int)
    show.add_argument("--response", action="store_true")
    args = parser.parse_args()
    action = args.action
    try:
        if action == "history":
            if not 1 <= args.limit <= 10000:
                parser.error("Choose a limit between 1 and 10000.")
            return capture.history(args.limit, args.nonstream)
        if action == "body":
            sys.stdout.buffer.write(capture.body(args.id, args.response))
            return 0
        if action == "prepare":
            config.prepare()
            print("Private credentials prepared. Claude settings unchanged.")
            return 0
        if action == "disconnect":
            config.route(connect=False)
            print("Direct provider routing restored.")
            return 0
        provider = config.provider()
        state = config.credentials(provider)
        reads = config.forwarded()
        if action == "serve":
            import uvicorn

            from .review import configured

            path = capture.configured_path()
            store = capture.Capture(path) if path else None
            app = gateway(
                state["upstream"],
                state["local"],
                provider=provider,
                capture=store,
                review_policy=configured(provider),
                read_paths=reads,
            )
            uvicorn.run(
                app,
                host="127.0.0.1",
                port=8317,
                proxy_headers=False,
                access_log=False,
                log_level="warning",
                timeout_graceful_shutdown=12,
                ws="none",
                server_header=False,
            )
            return 0
        # No provider request, including on health-check failure.
        with httpx.Client(trust_env=False, timeout=1.0) as client:
            for attempt in range(30 if action == "connect" else 1):
                try:
                    result = client.get(
                        LOCAL + "/healthz",
                        headers={"authorization": "Bearer " + state["local"]},
                    )
                    result.raise_for_status()
                    info = result.json()
                    if info.get("service") != config.NAME or info.get("status") != "ok":
                        raise ValueError("Incorrect local service")
                    break
                except httpx.ConnectError:
                    if action != "connect" or attempt == 29:
                        raise
                    time.sleep(0.25)
        if action == "connect":
            config.route(connect=True, server_checks=info.get("reviews") == "enabled")
        settings = config.read_object(config.settings_file())
        route = config.route_state(settings["env"], state)
        hook = config.hook_entry() in settings.get("hooks", {}).get("PreToolUse", [])
        print(
            f"Listener ready at {LOCAL} | Claude routing: {route} | veto hook: {hook}"
        )
        print("SQLite capture:", info.get("capture", "disabled"))
        print("Read-only forwarding:", ", ".join(sorted(reads)) if reads else "none")
        mode = settings["env"].get(config.MODE, "unset")
        active = info.get("reviews") == "enabled"
        print(
            "Gateway reviews:",
            "enabled" if active else "disabled",
            "| Claude server check setting:",
            mode,
        )
        if active:
            print("Review transport:", info.get("review_transport", "unknown"))
        if route == "gateway" and active and mode == "0":
            print(
                "This Claude setting can cause a duplicate review. Reconnect for server checks."
            )
        return int(
            route == "conflict"
            or (route == "gateway" and not hook)
            or (action == "status" and info.get("capture") == "degraded")
        )
    except httpx.HTTPError:
        print(
            "Local health check failed. Check the user service and local credentials.",
            file=sys.stderr,
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        if action in ("body", "history"):
            print("Capture or requested row unavailable.", file=sys.stderr)
            return 1
        if action == "serve":
            print(
                "Check provider.json, forward.json, review enrollment, capture setup and credentials.",
                file=sys.stderr,
            )
            return 1
        print(
            "Check provider.json, forward.json, private credentials and Claude user settings for missing or conflicting values.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
