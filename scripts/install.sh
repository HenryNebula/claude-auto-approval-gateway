#!/usr/bin/env bash
# Run from an activated project environment. No provider requests during setup.
set -euo pipefail
cd "$(dirname "$0")/.."
name=claude-harness-gateway
bin="$HOME/.local/bin/$name"
unit="$HOME/.config/systemd/user/$name.service"
if [[ ! -f "$HOME/.config/$name/provider.json" ]]; then
    echo "Configure ~/.config/$name/provider.json before installing. See README.md." >&2
    exit 1
fi
uv sync --locked --no-editable --reinstall-package "$name"
entry="$(uv run --no-sync python -c 'import sys;print(sys.prefix)')/bin/$name"
mkdir -p "$(dirname "$bin")" "$(dirname "$unit")"
if [[ ! -e "$bin" && ! -L "$bin" ]]; then
    ln -s "$entry" "$bin"
elif [[ ! "$bin" -ef "$entry" ]]; then
    echo "An unrelated launcher is already installed." >&2
    exit 1
fi
if [[ -e "$unit" ]] && ! grep -qxF 'ExecStart=%h/.local/bin/claude-harness-gateway serve' "$unit"; then
    echo "An unrelated user unit already exists." >&2
    exit 1
fi
"$bin" prepare
install -m 0644 "systemd/$name.service" "$unit"
systemctl --user daemon-reload
systemctl --user enable "$name.service"
systemctl --user restart "$name.service"
"$bin" connect
