#!/usr/bin/env bash
# Install ops scripts + systemd user units. Safe to re-run after every change on main.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"; dest="$HOME/.local/share/agent-hub-ops"
if [[ "${1:-}" == --hetzner-data ]]; then
  # Install only the data-disk checks on the Hetzner canary host.
  mountpoint -q /data
  units="$HOME/.config/systemd/user"
  mkdir -p "$dest" "$units"
  install -m755 "$here/../hub2/host/agent_hub_host/"disk_{alert,hygiene}.py "$dest/"
  install -m644 "$here"/systemd/hub-data-{alert,hygiene}.{service,timer} "$units/"
  systemctl --user daemon-reload
  systemctl --user enable --now hub-data-alert.timer hub-data-hygiene.timer
  exit
fi
# send.sh resolves its controller beside the installed ~/bin wrappers.
# Refuse an unknown pre-existing companion before ANY installation writes;
# allow exact current bytes or an owned matching installed pair on upgrades.
companion="$HOME/bin/session-ctl.sh"
owned_regular() {
  [ -f "$1" ] && [ ! -L "$1" ] && [ -O "$1" ] && [ "$(stat -c %h "$1")" = 1 ]
}
if [ -e "$companion" ] || [ -L "$companion" ]; then
  if ! owned_regular "$companion" || ! { cmp -s "$companion" "$here/lib/session-ctl.sh" ||
      { owned_regular "$dest/session-ctl.sh" && cmp -s "$companion" "$dest/session-ctl.sh"; }; }; then
    echo 'ops_controller_companion_conflict; existing files preserved' >&2
    exit 1
  fi
fi
mkdir -p "$dest" "$HOME/bin" "$HOME/.config/systemd/user"
install -m755 "$here/lib/session-ctl.sh" "$here/lib/watchdog.sh" "$here/lib/recovery_checks.py" "$dest/"
install -m755 "$here/lib/oncall-health.py" "$dest/"
install -m644 "$here"/systemd/oncall-health.{service,timer} "$HOME/.config/systemd/user/"
install -m755 "$here/lib/session-ctl.sh" "$companion"
# Mails dev@ for intakes Hub could not recover itself (developer_alert_raised).
install -m755 "$here/../scripts/hub-intake-recovery-alerts.py" "$dest/"
install -m755 "$here/../hub2/host/agent_hub_host/disk_hygiene.py" "$dest/disk_hygiene.py"
install -m755 "$here/../hub2/host/agent_hub_host/disk_alert.py" "$dest/disk_alert.py"
# Host-wide aplexer limits (docs/HOST-SESSION-LIMITS.md). Operators raise them on
# the host, so an existing file is never overwritten.
mkdir -p "$HOME/.config/aplexer"
[ -e "$HOME/.config/aplexer/limits.toml" ] || install -m644 "$here/aplexer/limits.toml" "$HOME/.config/aplexer/limits.toml"
install -m644 "$here"/systemd/hub-intake-recovery-alerts.service "$here"/systemd/hub-intake-recovery-alerts.timer "$HOME/.config/systemd/user/"
install -m644 "$here"/systemd/hub-disk-hygiene.service "$here"/systemd/hub-disk-hygiene.timer "$HOME/.config/systemd/user/"
install -m644 "$here"/systemd/hub-disk-alert.service "$here"/systemd/hub-disk-alert.timer "$HOME/.config/systemd/user/"
install -m644 "$here"/systemd/hub-session-hygiene.service "$here"/systemd/hub-session-hygiene.timer "$HOME/.config/systemd/user/"
install -m755 "$here/lib/send.sh" "$HOME/bin/orch-send"
install -m755 "$here/lib/send.sh" "$HOME/bin/oncall-send"
install -m644 "$here"/systemd/ops-watchdog.service "$here"/systemd/ops-watchdog.timer "$HOME/.config/systemd/user/"
mkdir -p "$HOME/tmp/briefs" && install -m644 "$here/orchestrator/brief.md" "$HOME/tmp/briefs/orchestrator-main.md"
# Agent rm guard (incident 504d662b): refuse recursive rm of $HOME and critical dirs.
mkdir -p "$dest/guard-bin" "$HOME/.config/environment.d"
install -m755 "$here/guard-bin/rm" "$dest/guard-bin/rm"
install -m755 "$here/guard-bin/check-local-bin" "$dest/guard-bin/check-local-bin"
install -m755 "$here/guard-bin/principal-alert.sh" "$dest/guard-bin/principal-alert.sh"
# Hub push-hold guard (intake 690a95f5): git push / gh dispatch to a held project.
install -m755 "$here/guard-bin/git" "$here/guard-bin/gh" "$here/guard-bin/push-hold-check" "$dest/guard-bin/"
install -m644 "$here/guard-bin/env.sh" "$dest/guard-bin/env.sh"
printf 'PATH=%s:${PATH}\nBASH_ENV=%s\n' "$dest/guard-bin" "$dest/guard-bin/env.sh" > "$HOME/.config/environment.d/50-agent-rm-guard.conf"
hook='[ -f "$HOME/.local/share/agent-hub-ops/guard-bin/env.sh" ] && . "$HOME/.local/share/agent-hub-ops/guard-bin/env.sh"  # agent rm guard (504d662b)'
for rc in "$HOME/.bashrc" "$HOME/.profile"; do
  touch "$rc"; grep -qF 'agent rm guard (504d662b)' "$rc" || printf '\n%s\n' "$hook" >> "$rc"
done
systemctl --user set-environment PATH="$dest/guard-bin:$(systemctl --user show-environment | sed -n 's/^PATH=//p')" BASH_ENV="$dest/guard-bin/env.sh" || true
systemctl --user daemon-reload
systemctl --user enable --now ops-watchdog.timer
systemctl --user enable --now oncall-health.timer
systemctl --user enable --now hub-intake-recovery-alerts.timer
systemctl --user enable --now hub-disk-hygiene.timer
systemctl --user enable --now hub-disk-alert.timer
systemctl --user enable --now hub-session-hygiene.timer
# The Hub1 orphan sweeper is replaced by hub-session-hygiene.
systemctl --user disable --now agent-orphan-sweeper.timer 2>/dev/null || true
# enable --now leaves an already-active timer on its old schedule; restart so a
# changed unit file takes effect (the alert timer sat "elapsed" for 11 days).
systemctl --user restart hub-disk-hygiene.timer hub-disk-alert.timer hub-session-hygiene.timer
echo "installed: $dest, ~/bin/orch-send, ~/bin/oncall-send, ops-watchdog.timer, hub-intake-recovery-alerts.timer, hub-disk-hygiene.timer, hub-disk-alert.timer, hub-session-hygiene.timer"
