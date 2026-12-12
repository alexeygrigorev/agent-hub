#!/usr/bin/env python3
"""Validate the canonical Hub2 release contract; actionlint checks YAML semantics."""
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
def validate_concurrency():
    workflows = ROOT / ".github/workflows"
    for filename, prefix in (
        ("hub2.yml", "hub2-${{ github.workflow }}"),
        ("python-tests.yml", "python-tests"),
        ("release-tooling.yml", "release-tooling"),
    ):
        source = (workflows / filename).read_text()
        expected = (
            f"  group: {prefix}-${{{{ github.event_name == 'pull_request' && github.ref || "
            "format('{0}-{1}', github.sha, github.run_id) }}\n"
            "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
        )
        match = re.search(r"(?m)^concurrency:\n((?:  .*\n)+)", source)
        if not match or re.sub(r"(?m)^  #.*\n", "", match[1]) != expected:
            raise ValueError(f"{filename}: use one group per PR and a separate group per non-PR run")

    deploy = (workflows / "deploy.yml").read_text()
    if re.search(r"(?m)^concurrency:", deploy):
        raise ValueError("deploy.yml: only production jobs may share the production queue")
    for job in ("deploy", "rollback_pending"):
        header = f"\n  {job}:\n"
        _, found, tail = deploy.partition(header)
        body = re.split(r"(?m)^  [a-zA-Z][\w-]*:\n", tail, maxsplit=1)[0]
        if not found or ("    concurrency:\n      group: agent-hub-production\n"
                         "      cancel-in-progress: false\n      queue: max\n") not in body:
            raise ValueError(f"deploy.yml: {job} must use the shared non-cancelling production queue")


def validate():
    validate_concurrency()
    result = subprocess.run(["node", "--test", "test/release-contract.test.mjs"],
                            cwd=ROOT, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(result.stdout + result.stderr)
    for name in ("deploy.yml", "host-canary.yml", "rollback.yml"):
        content = (ROOT / ".github/workflows" / name).read_text()
        if "contents: read" not in content:
            raise ValueError(name + ": read-only repository permission required")
        if re.search(r"(?i)(bearer\s+[a-f0-9]{32,}|cfpat-[a-z0-9_-]{20,})", content):
            raise ValueError(name + ": possible literal credential")
        # Reusable jobs inherit the called workflow timeout; executable jobs must bound it.
        for block in re.split(r"(?m)^  [a-zA-Z][\w-]*:\n", content.split("jobs:\n", 1)[1])[1:]:
            if "runs-on:" in block and "timeout-minutes:" not in block:
                raise ValueError(name + ": executable job timeout missing")
        print(name + " passed all checks")
    print("All CI/CD workflow validations PASSED")
if __name__ == "__main__":
    try:
        validate()
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
