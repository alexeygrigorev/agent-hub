# Sourced by login/interactive shells and via BASH_ENV: put the agent guards
# (rm 504d662b; git/gh push hold 690a95f5) first. Locate this file itself:
# Hub sessions run with a per-engine HOME, so "$HOME/..." would miss it.
_g=${BASH_SOURCE[0]:-}; _g=${_g%/*}
[ -x "$_g/rm" ] || _g="$HOME/.local/share/agent-hub-ops/guard-bin"
case ":$PATH:" in *":$_g:"*) ;; *) [ -x "$_g/rm" ] && PATH="$_g:$PATH" ;; esac
export PATH; unset _g
