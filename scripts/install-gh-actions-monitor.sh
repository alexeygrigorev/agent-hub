#!/usr/bin/env bash
# Idempotent installer for the GitHub Actions failure monitor timer (Chunk 6 GAP-14).
#   sudo bash scripts/install-gh-actions-monitor.sh [--user NAME]   install + enable timer
#   bash scripts/install-gh-actions-monitor.sh --verify              render units to a temp dir and run systemd-analyze verify (no install)
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
VERIFY=0
while (($#)); do
  case "$1" in
    --user) RUN_USER="$2"; shift 2 ;;
    --verify) VERIFY=1; shift ;;
    *) echo "usage: install-gh-actions-monitor.sh [--user NAME] [--verify]" >&2; exit 2 ;;
  esac
done
RUN_GROUP="$(id -gn "$RUN_USER")"
LIB=/usr/local/sbin/gh-actions-monitor
UNITS=(gh-actions-monitor.service gh-actions-monitor.timer)

render() { sed -e "s/@MONITOR_USER@/$RUN_USER/" -e "s/@MONITOR_GROUP@/$RUN_USER/" "$REPO_ROOT/deploy/$1"; }

if (( VERIFY )); then
  command -v systemd-analyze >/dev/null || { echo "systemd-analyze not available" >&2; exit 1; }
  VERIFY_BASE="${TMPDIR:-$REPO_ROOT/.local/tmp}"
  mkdir -p "$VERIFY_BASE"
  TMP="$(mktemp -d "$VERIFY_BASE/gh-actions-monitor-verify.XXXXXX")"
  trap 'rm -rf -- "$TMP"' EXIT
  install -m 755 "$REPO_ROOT/scripts/gh_actions_monitor.py" "$TMP/gh_actions_monitor.py"
  python3 -c "import ast; ast.parse(open('$TMP/gh_actions_monitor.py').read())"
  for u in "${UNITS[@]}"; do render "$u" | sed "s#$LIB/#$TMP/#" > "$TMP/$u"; done
  sed -i "s#^ExecStart=$TMP/gh_actions_monitor.py#ExecStart=/usr/bin/python3 $TMP/gh_actions_monitor.py#" "$TMP/gh-actions-monitor.service"
  systemd-analyze verify "$TMP"/gh-actions-monitor.service "$TMP"/gh-actions-monitor.timer
  echo "verify ok"
  exit 0
fi

[[ "${EUID:-$(id -u)}" -eq 0 ]] || { echo "run as root: sudo bash scripts/install-gh-actions-monitor.sh" >&2; exit 2; }
id "$RUN_USER" >/dev/null 2>&1 || { echo "user $RUN_USER does not exist" >&2; exit 2; }
command -v gh >/dev/null 2>&1 || { echo "gh CLI is required on PATH for $RUN_USER" >&2; exit 2; }
install -d -o root -g root -m 755 "$LIB"
install -o root -g root -m 755 "$REPO_ROOT/scripts/gh_actions_monitor.py" "$LIB/gh_actions_monitor.py"
for u in "${UNITS[@]}"; do
  render "$u" | install -o root -g root -m 644 /dev/stdin "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl enable --now gh-actions-monitor.timer
echo "GitHub Actions monitor timer installed for user $RUN_USER (every 15 min)."
