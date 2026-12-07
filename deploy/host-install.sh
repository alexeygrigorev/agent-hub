#!/bin/sh
# Linux user-service installer. Pairing code is read privately by `hub host enroll`.
# curl -fsSL https://hub.dtcdev.click/cli/host-install.sh | sh
set -eu
umask 077
BASE="${HUB_BASE_URL:-https://hub.dtcdev.click}"
ROOT="$HOME/.local/share/agent-hub2"
mkdir -p "$ROOT/tmp" "$HOME/.local/bin"
WORK="$(mktemp -d "$ROOT/tmp/install.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT HUP INT TERM
# The first updater is authenticated by HTTPS. It verifies all subsequent
# artifacts against the release manifest before installing anything.
curl --proto '=https' --proto-redir '=https' -fsSL "${BASE%/}/cli/hub2-self-update.py" -o "$WORK/updater.py"
CONFIG="$HOME/.config/agent-hub/v2.json"
if [ -f "$CONFIG" ] && [ -L "$ROOT/current" ] && [ -f "$ROOT/current/release.json" ]; then
    RESTART_INSTALL=true
else
    RESTART_INSTALL=false
    python3 "$WORK/updater.py" --base-url "$BASE" --no-restart --install-service
    if [ ! -f "$CONFIG" ]; then
        "$ROOT/current/bin/python" "$ROOT/current/hub2-enroll.py" --server "$BASE" --root "${HUB_WORKSPACE_ROOT:-$HOME}" \
            --engine codex --engine claude --engine go --engine zai --engine antigravity
    fi
fi
# GitHub identity for managed workers: an operator-provided GH_TOKEN or
# GITHUB_TOKEN in this installer's environment is stored in the service
# EnvironmentFile (mode 600, never echoed) so every worker placed on this
# host inherits it automatically. Existing hosts pick it up on restart.
if [ -n "${GH_TOKEN:-}" ] || [ -n "${GITHUB_TOKEN:-}" ]; then
    HOST_ENV="$HOME/.config/agent-hub/host.env"
    mkdir -p "$(dirname "$HOST_ENV")"
    : >> "$HOST_ENV"
    chmod 600 "$HOST_ENV"
    STRIPPED="$WORK/host.env.stripped"
    grep -v -e '^GH_TOKEN=' -e '^GITHUB_TOKEN=' "$HOST_ENV" > "$STRIPPED" || true
    cat "$STRIPPED" > "$HOST_ENV"
    if [ -n "${GH_TOKEN:-}" ]; then printf 'GH_TOKEN=%s\n' "$GH_TOKEN" >> "$HOST_ENV"; fi
    if [ -n "${GITHUB_TOKEN:-}" ]; then printf 'GITHUB_TOKEN=%s\n' "$GITHUB_TOKEN" >> "$HOST_ENV"; fi
    chmod 600 "$HOST_ENV"
fi
# There is one CLI, `hub`; host administration is `hub host ...`. An existing
# `hub` is left untouched. Only the hub2 links this maintained installer could
# have created (exact maintained ROOT, current/venv entry layout) are retired;
# any other hub2 link belongs to someone else and stays untouched.
if [ -L "$HOME/.local/bin/hub2" ]; then
    case "$(readlink "$HOME/.local/bin/hub2")" in
        "$ROOT/current/bin/hub2"|"$ROOT/venv/bin/hub2") rm -f "$HOME/.local/bin/hub2" ;;
    esac
fi
if [ ! -e "$HOME/.local/bin/hub" ] && [ ! -L "$HOME/.local/bin/hub" ]; then
    ln -s "$ROOT/current/hub.pyz" "$HOME/.local/bin/hub"
fi
loginctl enable-linger "$(id -un)"
if [ "$RESTART_INSTALL" = true ]; then
    # A newer version must restart the existing daemon, even when it is active.
    python3 "$WORK/updater.py" --base-url "$BASE" --install-service
else
    systemctl --user start agent-hub2-host.service
    python3 "$WORK/updater.py" --root "$ROOT" --check-service-ready
    systemctl --user enable agent-hub2-host.service
    systemctl --user enable --now agent-hub2-host-update.timer
fi
printf '%s\n' 'Hub2 host installed and enrolled.'
