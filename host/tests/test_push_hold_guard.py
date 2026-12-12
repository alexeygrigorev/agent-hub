"""Intake 690a95f5: agent-shell git/gh guard honours Hub push holds.

Real git pushes go to a local bare repository through `url.insteadOf`, so the
held GitHub URL is only a name: nothing here can reach GitHub.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[2] / "ops" / "guard-bin"
HELD = "git@github.com:DataTalksClub/website.git"
FREE = "git@github.com:someone/free.git"


@pytest.fixture
def env(tmp_path):
    guard = tmp_path / "guard"
    shutil.copytree(GUARD, guard)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    holds = tmp_path / "holds.json"
    holds.write_text(json.dumps({"items": [{"project": "DataTalksClub/website",
                                            "aliases": ["dtc-website"], "reason": "queue"}]}))
    (stubs / "hub").write_text(f'#!/bin/sh\n[ -f "{holds}" ] || exit 1\ncat "{holds}"\n')
    (stubs / "gh").write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/gh-calls"\n')
    for f in stubs.iterdir():
        f.chmod(0o755)
    real_git = shutil.which("git", path="/usr/bin:/bin")
    e = {"PATH": f"{guard}:{stubs}:{Path(real_git).parent}", "HOME": str(tmp_path),
         "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, env=e)
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, env=e)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=e)
    for url in (HELD, FREE):
        subprocess.run(["git", "-C", str(work), "config", f"url.{bare}.insteadOf", url,
                        "--add"], check=True, env=e)
    return {"env": e, "work": work, "bare": bare, "tmp": tmp_path, "holds": holds, "guard": guard}


def sh(ctx, *args, cwd=None):
    return subprocess.run(list(args), cwd=cwd or ctx["work"], env=ctx["env"],
                          capture_output=True, text=True, timeout=60)


def bare_has_main(ctx):
    return subprocess.run(["git", "--git-dir", str(ctx["bare"]), "rev-parse", "-q", "--verify", "refs/heads/main"],
                          capture_output=True, env=ctx["env"]).returncode == 0


def test_git_push_to_held_project_is_refused_and_nothing_lands(env):
    sh(env, "git", "remote", "add", "origin", HELD)
    for args in (["git", "push", "origin", "HEAD:main"], ["git", "push"], ["git", "push", HELD, "main"],
                 ["git", "-C", str(env["work"]), "push", "-u", "origin", "main"]):
        res = sh(env, *args, cwd=env["tmp"] if "-C" in args else None)
        assert res.returncode == 1 and "Hub push hold on DataTalksClub/website" in res.stderr, (args, res)
    assert not bare_has_main(env)


def test_git_push_elsewhere_and_other_commands_pass(env):
    sh(env, "git", "remote", "add", "origin", FREE)
    assert sh(env, "git", "status", "--short").returncode == 0
    res = sh(env, "git", "push", "origin", "HEAD:main")
    assert res.returncode == 0, res.stderr
    assert bare_has_main(env)


def test_insteadof_rewrite_cannot_hide_a_held_project(env):
    # The expanded URL is a local path; the raw configured URL is the held project.
    sh(env, "git", "remote", "add", "up", HELD)
    res = sh(env, "git", "push", "up", "HEAD:refs/heads/x")
    assert res.returncode == 1 and not bare_has_main(env)


def test_unreadable_holds_fail_closed_then_cache_answers(env):
    env["holds"].unlink()
    sh(env, "git", "remote", "add", "origin", FREE)
    res = sh(env, "git", "push", "origin", "HEAD:main")
    assert res.returncode == 1 and "unreadable" in res.stderr
    env["holds"].write_text(json.dumps({"items": []}))
    assert sh(env, "git", "push", "origin", "HEAD:main").returncode == 0  # refreshes the cache
    env["holds"].unlink()
    res = sh(env, "git", "push", "origin", "HEAD:refs/heads/y")
    assert res.returncode == 0 and "cached" in res.stderr


@pytest.mark.parametrize("args", [
    ["workflow", "run", "deploy-coolify-prod.yml", "-R", "DataTalksClub/website", "-f", "ignore_pin=true"],
    ["workflow", "run", "deploy-coolify-prod.yml", "--repo=https://github.com/DataTalksClub/website"],
    ["run", "rerun", "49019801023", "-R", "DataTalksClub/website"],
    ["pr", "merge", "12", "-R", "github.com/DataTalksClub/website"],
    ["api", "-X", "POST", "repos/DataTalksClub/website/actions/workflows/deploy-coolify-prod.yml/dispatches",
     "-f", "ref=main"],
    ["api", "repos/DataTalksClub/website/dispatches", "-f", "event_type=deploy"],
    ["api", "-X", "PATCH", "repos/DataTalksClub/website/git/refs/heads/main", "-f", "sha=abc"],
])
def test_gh_dispatch_and_merge_on_held_project_refused(env, args):
    res = sh(env, "gh", *args, cwd=env["tmp"])
    assert res.returncode == 1 and "Hub push hold" in res.stderr, res
    assert not (env["tmp"] / "gh-calls").exists()


def test_gh_workflow_run_uses_checkout_remote_when_no_repo_flag(env):
    sh(env, "git", "remote", "add", "origin", HELD)
    res = sh(env, "gh", "workflow", "run", "deploy-coolify-prod.yml")
    assert res.returncode == 1 and not (env["tmp"] / "gh-calls").exists()


@pytest.mark.parametrize("args", [
    ["workflow", "run", "deploy.yml", "-R", "someone/free"],
    ["run", "list", "-R", "DataTalksClub/website"],
    ["api", "repos/DataTalksClub/website/actions/runs/1"],
    ["auth", "git-credential"],
])
def test_gh_reads_and_unheld_repos_pass(env, args):
    res = sh(env, "gh", *args, cwd=env["tmp"])
    assert res.returncode == 0, res.stderr
    assert (env["tmp"] / "gh-calls").read_text().strip() == " ".join(args)


def test_env_sh_finds_guard_without_home(env, tmp_path):
    res = subprocess.run(["bash", "-c", "command -v git"], capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "nohome"),
                              "BASH_ENV": str(env["guard"] / "env.sh")})
    assert res.stdout.strip() == str(env["guard"] / "git")


@pytest.mark.parametrize("tool", ["gh", "git"])
def test_path_wrapper_that_looks_up_the_tool_again_does_not_loop(env, tool):
    # Mirrors ~/bin/gh: exec the first "<tool>" on PATH that is not itself.
    wrap = env["tmp"] / "wrap"
    wrap.mkdir()
    (wrap / tool).write_text(
        '#!/usr/bin/env bash\n'
        f'for p in $(echo "$PATH" | tr ":" "\\n"); do\n'
        f'  if [[ -x "$p/{tool}" && "$(readlink -f "$p/{tool}")" != "$(readlink -f "$0")" ]]; then\n'
        f'    exec "$p/{tool}" "$@"; fi\ndone\nexit 99\n')
    (wrap / tool).chmod(0o755)
    guard, rest = env["env"]["PATH"].split(":", 1)
    env["env"]["PATH"] = f"{guard}:{wrap}:{rest}"
    args = ["run", "list"] if tool == "gh" else ["status", "--short"]
    res = subprocess.run([tool, *args], cwd=env["work"], env=env["env"], capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    if tool == "gh":
        assert (env["tmp"] / "gh-calls").read_text().strip() == "run list"
        res = subprocess.run(["gh", "workflow", "run", "x", "-R", "DataTalksClub/website"], cwd=env["tmp"],
                             env=env["env"], capture_output=True, text=True, timeout=20)
        assert res.returncode == 1 and "Hub push hold" in res.stderr
