"""Reversible user settings migration. Tokens stay in private files outside Git."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import tempfile
from pathlib import Path

from .relay import LOCAL, Provider, checked_read_path, unique_fields

URL = "ANTHROPIC_BASE_URL"
TOKEN = "ANTHROPIC_AUTH_TOKEN"
MODE = "CLAUDE_CODE_AUTO_MODE_SERVER"
NAME = "claude-harness-gateway"


def config_dir() -> Path:
    return Path.home() / ".config" / NAME


def settings_file() -> Path:
    return Path.home() / ".claude" / "settings.json"


def credentials_file() -> Path:
    return config_dir() / "credentials.json"


def read_object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular configuration file")
    data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise TypeError("Invalid configuration")
    return data


def write_private(path: Path, obj: dict, *, expected: dict | None = None) -> None:
    # The temp file is private from creation. Compare again to avoid clobbering
    # concurrent edits while starting the service or checking readiness.
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            if expected is None:
                os.link(tmp, path)
            else:
                if read_object(path) != expected:
                    raise ValueError("Configuration changed during migration")
                os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def check_token(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or not all(32 < ord(c) < 127 for c in value)
    ):
        raise ValueError("Invalid credential")


def provider() -> Provider:
    directory = config_dir()
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("Configuration directory must be private")
    data = read_object(directory / "provider.json")
    if not isinstance(data["models"], list) or not isinstance(data["base_url"], str):
        raise TypeError("Expected a provider URL and a list of models")
    return Provider(data["base_url"].removesuffix("/"), frozenset(data["models"]))


def forwarded() -> frozenset[str]:
    """Operator-selected read-only paths relayed to the provider host."""
    path = config_dir() / "forward.json"
    if not path.exists():
        return frozenset()
    if path.stat().st_mode & 0o077:
        raise ValueError("Forwarding configuration must be private")
    data = read_object(path)
    reads = data.get("read")
    if set(data) != {"read"} or not isinstance(reads, list) or not reads:
        raise ValueError("Expected a nonempty list of read paths")
    checked = [checked_read_path(item) for item in reads]
    if len(set(checked)) != len(checked):
        raise ValueError("Duplicate read path")
    return frozenset(checked)


def credentials(expected: Provider | None = None) -> dict:
    path = credentials_file()
    if path.stat().st_mode & 0o077 or path.parent.stat().st_mode & 0o077:
        raise ValueError("Credentials must be private")
    data = read_object(path)
    check_token(data["local"])
    check_token(data["upstream"])
    if expected is None:
        expected = provider()
    if (
        data["upstream"] == data["local"]
        or data["origin"].removesuffix("/") != expected.base_url
    ):
        raise ValueError("Invalid migration state")
    return data


def prepare() -> None:
    env = read_object(settings_file())["env"]
    if env.get("ANTHROPIC_API_KEY"):
        raise ValueError("Expected bearer authentication only")
    if credentials_file().exists():
        state = credentials()
        if (env.get(URL), env.get(TOKEN)) not in (
            (state["origin"], state["upstream"]),
            (LOCAL, state["local"]),
        ):
            raise ValueError("Provider setting conflict")
        return
    if env[URL].removesuffix("/") != provider().base_url:
        raise ValueError("Claude base URL differs from the configured provider")
    check_token(env[TOKEN])
    write_private(
        credentials_file(),
        {
            "local": secrets.token_urlsafe(32),
            "upstream": env[TOKEN],
            "origin": env[URL],
            "previous_mode": env.get(MODE),
        },
    )


def hook_entry() -> dict:
    exe = Path.home() / ".local" / "bin" / NAME
    return {
        "matcher": "^(Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit)$",
        "hooks": [
            {
                "type": "command",
                "command": shlex.quote(str(exe)) + " hook",
                "timeout": 5,
                "onFailure": "block",
            }
        ],
    }


def route_state(env: dict, state: dict) -> str:
    if env.get("ANTHROPIC_API_KEY"):
        return "conflict"
    if env.get(URL) == LOCAL and env.get(TOKEN) == state["local"]:
        return "gateway" if env.get(MODE) in (None, "0", "1") else "conflict"
    if (
        env.get(URL) == state["origin"]
        and env.get(TOKEN) == state["upstream"]
        and env.get(MODE) == state["previous_mode"]
    ):
        return "direct"
    return "conflict"


def route(*, connect: bool, server_checks=False) -> None:
    state = credentials()
    path = settings_file()
    before = read_object(path)
    current = route_state(before["env"], state)
    if current == "conflict":
        raise ValueError("Provider settings changed")
    if not connect and current == "direct":
        return
    env = dict(before["env"])
    hooks = dict(before.get("hooks", {}))
    entries = list(hooks.get("PreToolUse", []))
    entry = hook_entry()
    if connect:
        env.update(
            {URL: LOCAL, TOKEN: state["local"], MODE: "1" if server_checks else "0"}
        )
        if entry not in entries:
            entries.append(entry)
    else:
        env.update({URL: state["origin"], TOKEN: state["upstream"]})
        if state["previous_mode"] is None:
            env.pop(MODE, None)
        else:
            env[MODE] = state["previous_mode"]
        if entry in entries:
            entries.remove(entry)
    if entries:
        hooks["PreToolUse"] = entries
    else:
        hooks.pop("PreToolUse", None)
    after = {**before, "env": env, "hooks": hooks}
    if not hooks:
        after.pop("hooks")
    if before != after:
        write_private(path, after, expected=before)
