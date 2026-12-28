#!/usr/bin/env python3
"""Verify a dev push or promote it through a protected PR. Requires Python 3.11+ and gh."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

REPO = "xukp20/harness-mux"
PLATFORMS = {"ubuntu-latest", "macos-latest", "windows-latest"}
JOBS = {f"Test ({platform} / Python 3.11)" for platform in PLATFORMS}
GATE = "Verify dev push CI"


class Stop(RuntimeError):
    pass


def command(*args: str) -> str:
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, encoding="utf-8",
                          timeout=90).stdout.strip()


def api(path: str, method="GET", **fields):
    options = [item for k, v in fields.items() for item in ("-f", f"{k}={v}")]
    return json.loads(command("gh", "api", "--hostname", "github.com", "-X", method,
                              f"repos/{REPO}/{path}", *options))


def sha(value: str) -> str:
    if not re.fullmatch("[a-f0-9]{40}", value):
        raise Stop("Expected a full commit SHA")
    return value


def tip(branch: str) -> str:
    return sha(api(f"git/ref/heads/{branch}")["object"]["sha"])


def check_source(pr: dict, expected: str):
    for side, branch in (("head", "dev"), ("base", "main")):
        ref = pr[side]
        if ref["ref"] != branch or (ref.get("repo") or {}).get("full_name") != REPO:
            raise Stop(f"Only {REPO}:dev -> {REPO}:main is allowed")
    if pr["head"]["sha"] != expected:
        raise Stop("The pull request head changed")


def check_ci(branch: str, commit: str) -> bool:
    """A green PR, another SHA, a manual run or skipped matrix jobs cannot qualify."""
    path = f"actions/workflows/ci.yml/runs?event=push&branch={branch}&head_sha={commit}&per_page=1"
    runs = api(path)["workflow_runs"]
    if not runs:
        return False
    run = runs[0]
    if (run["event"] != "push" or run["head_branch"] != branch or run["head_sha"] != commit
            or run["head_repository"]["full_name"] != REPO or run["path"] != ".github/workflows/ci.yml"):
        raise Stop("Wrong workflow, repository, branch or commit")
    if run["status"] != "completed":
        return False
    if run["conclusion"] != "success":
        raise Stop(f"{branch} push CI did not pass: {run['html_url']}")
    jobs = api(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
    for name in sorted(JOBS):
        if [j["conclusion"] for j in jobs if j["name"] == name] != ["success"]:
            raise Stop(f"Expected exactly one successful {name} in {run['html_url']}")
    print(f"{branch} {commit} passed all platforms. {run['html_url']}", flush=True)
    return True


def wait(label, probe, deadline):
    print(f"Checking {label}...", flush=True)
    while not probe():
        if time.monotonic() >= deadline:
            raise Stop(f"Timed out waiting for {label}")
        time.sleep(20)


def verify_dev(commit: str, deadline: float):
    def ready():
        if tip("dev") != commit:
            raise Stop("Remote dev moved. Start again with the new commit")
        return check_ci("dev", commit)

    wait("dev push CI", ready, deadline)


def check_rules():
    rules = api("rules/branches/main")
    required = {entry["context"] for rule in rules if rule["type"] == "required_status_checks"
                and rule["parameters"]["strict_required_status_checks_policy"]
                for entry in rule["parameters"]["required_status_checks"] if entry.get("integration_id") == 15368}
    if not any(rule["type"] == "pull_request" for rule in rules) or not (JOBS | {GATE}) <= required:
        raise Stop("Restore the main PR and required GitHub Actions checks before promotion")


def promote(commit: str, title: str, body: str, deadline: float):
    check_rules()
    base = tip("main")
    if api(f"compare/{base}...{commit}?per_page=1")["status"] != "ahead":
        raise Stop("Expected dev strictly ahead of main. Bring main into dev and retest first")
    prs = api(f"pulls?state=open&base=main&head={REPO.split('/')[0]}:dev")
    if len(prs) > 1:
        raise Stop("Multiple open promotions")
    pr = prs[0] if prs else api("pulls", "POST", head="dev", base="main", title=title, body=body)
    check_source(pr, commit)
    number = int(pr["number"])
    print(pr["html_url"], flush=True)

    def ready():
        current = api(f"pulls/{number}")
        check_source(current, commit)
        if current["state"] != "open" or current.get("draft") or current["base"]["sha"] != base:
            raise Stop("PR closed, draft or base changed. Inspect it before proceeding")
        if current["mergeable"] is False:
            raise Stop("Resolve conflicts on dev")
        # Do not treat a skipped required check as a successful test.
        view = json.loads(command("gh", "pr", "view", str(number), "--repo", REPO,
                                  "--json", "statusCheckRollup,headRefOid"))
        if view["headRefOid"] != commit:
            raise Stop("PR head moved")
        green = set()
        for job in view["statusCheckRollup"] or []:
            if job.get("name") in JOBS | {GATE} and job.get("status") == "COMPLETED":
                if job["conclusion"] != "SUCCESS":
                    raise Stop(f"Check failed or was skipped: {job['name']}. Fix on dev")
                green.add(job["name"])
        return green == JOBS | {GATE} and current["mergeable_state"] == "clean"

    wait(f"PR #{number} checks", ready, deadline)
    check_rules()
    verify_dev(commit, deadline)
    if tip("main") != base:
        raise Stop("Remote main moved")
    result = api(f"pulls/{number}/merge", "PUT", sha=commit, merge_method="merge")
    if result.get("merged") is not True:
        raise Stop(f"GitHub did not merge PR #{number}")
    merged = sha(result["sha"])
    print(f"Merged {merged}. Checking post-merge CI.", flush=True)
    wait("main push CI", lambda: check_ci("main", merged), deadline)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Open or reuse a PR and merge after all checks")
    mode.add_argument("--check-pr", action="store_true", help="Validate the current Actions pull_request event")
    mode.add_argument("--verify-main", metavar="SHA", help="Repeat post-merge CI verification only")
    parser.add_argument("--title", help="Title for a new promotion PR")
    parser.add_argument("--body", default="Promote the verified dev commit after the required PR checks pass.")
    parser.add_argument("--timeout", type=int, default=3600, help="Total waiting budget in seconds")
    args = parser.parse_args()
    deadline = time.monotonic() + args.timeout
    if args.verify_main:
        merged = sha(args.verify_main)
        wait("main push CI", lambda: check_ci("main", merged), deadline)
        return
    if args.check_pr:
        if os.environ.get("GITHUB_EVENT_NAME") != "pull_request" or os.environ.get("GITHUB_REPOSITORY") != REPO:
            raise Stop("Expected the repository pull_request event")
        pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["pull_request"]
        commit = sha(pr["head"]["sha"])
        check_source(pr, commit)
    else:
        if command("git", "branch", "--show-current") != "dev" or command("git", "status", "--porcelain"):
            raise Stop("Run from a clean dev checkout")
        commit = sha(command("git", "rev-parse", "HEAD"))
    verify_dev(commit, deadline)
    if args.apply:
        promote(commit, args.title or command("git", "log", "-1", "--format=%s"), args.body, deadline)


if __name__ == "__main__":
    try:
        main()
    except (Stop, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Promotion stopped: {error}")
