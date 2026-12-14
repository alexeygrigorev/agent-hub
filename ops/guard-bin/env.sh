# Sourced by login/interactive shells and via BASH_ENV: put the agent guards
# (rm 504d662b; git/gh push hold 690a95f5) first. Locate this file itself:
# Hub sessions run with a per-engine HOME, so "$HOME/..." would miss it.
# BASH_SOURCE is bash-only — /bin/sh (dash) dies on it with "Bad substitution"
# and takes every /bin/sh -lc caller's command with it, so the array lookup is
# eval'd only under bash; other shells fall back to the $HOME path.
_g=
if [ -n "${BASH_VERSION:-}" ]; then
    eval '_g=${BASH_SOURCE[0]:-}'
    _g=${_g%/*}
fi
[ -x "$_g/rm" ] || _g="$HOME/.local/share/agent-hub-ops/guard-bin"
case ":$PATH:" in *":$_g:"*) ;; *) [ -x "$_g/rm" ] && PATH="$_g:$PATH" ;; esac
export PATH; unset _g
