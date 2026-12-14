"""Translate aplexer task arguments for the native Copilot CLI.

Point the engine at a wrapper calling main with the pinned CLI executable
from the installed host release. Aplexer needs nonempty task_argv for custom
engines: use ["-s"] and keep ["--allow-all-tools"] in skip_permissions_argv.
"""
import os
import sys


def copilot_argv(args):
    """Aplexer appends the prompt after task, permission and engine flags."""
    if not args:
        raise ValueError('missing prompt')
    # Also accept an already paired native prompt before the remaining flags.
    # A mode marker before another option never owns that option.
    flags = list(args)
    for index, flag in enumerate(flags[:-1]):
        if flag in ('-p', '--prompt') and not flags[index + 1].startswith('-'):
            prompt = flags.pop(index + 1)
            break
    else:
        prompt = flags.pop()
    result = ['copilot', '-p', prompt]
    # Canonicalize only these switches. In particular, --no-skip-permissions
    # must not grant tool access when the input contains no such permission.
    if '--allow-all-tools' in flags:
        result.append('--allow-all-tools')
    if '-s' in flags or '--silent' in flags:
        result.append('-s')
    result.extend(arg for arg in flags if arg not in ('-p', '--prompt', '--allow-all-tools', '-s', '--silent'))
    return result


def main(binary='copilot'):
    try:
        argv = copilot_argv(sys.argv[1:])
    except ValueError as exc:
        sys.exit(f'copilot-aplexer: {exc}')
    os.execvp(binary, argv)


if __name__ == '__main__':
    main()
