# Harness Mux repository instructions

## Changes and promotion

- Read CONTRIBUTING.md. Target `dev` for development and contributor PRs. Fetch both remote branches first. If dev is behind main after a promotion, integrate main into dev before new work. Preserve other contributors' commits.
- Run the relevant tests locally. Push changes to `dev` only. Never push or force-push `main`, bypass a rule, disable a check or delete the long-lived branches.
- Verify the latest **push to dev** for the exact commit. Linux, macOS and Windows must all succeed. A PR check, manual dispatch or a run for an older commit does not qualify.
- When authorized to promote, use a clean dev checkout and run `python3 scripts/promote.py --apply`. It waits for dev CI, creates or reuses the same-repository dev → main PR, waits for the required checks, merges the pinned head and verifies main CI. The command without `--apply` only verifies dev.
- On failure, fix on dev and repeat. If a branch moved, inspect and retest the new head. Never repair main directly. Report the PR, commit and final CI result. Installation, release publication and machine upgrades are separate operations.
