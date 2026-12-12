#!/usr/bin/env python3
"""Run the shared CLI from a source checkout or installed runtime tree."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "runtime-deps")]

# Fast-path local `hmux upgrade` (even with leading global options like `--config-file` or
# `--node local`) before importing `harness_mux.cli`, which imports C extensions (`psutil`)
# from `runtime-deps` and would lock the directory against rename on Windows.
def _extract_local_upgrade_argv(argv: list[str]) -> tuple[list[str], dict[str, object]] | None:
    value_flags = {
        "--home", "--config-file", "--state-dir", "--bus-dir", "--node",
        "--binary", "--app-socket", "--as", "--sender",
    }
    i = 0
    node_val = None
    home_val = None
    config_file_val = None
    state_dir_val = None
    while i < len(argv):
        tok = argv[i]
        if tok in ("-h", "--help"):
            return None
        if tok == "--external":
            i += 1
            continue
        if tok in value_flags:
            if i + 1 >= len(argv):
                return None
            if tok == "--node":
                node_val = argv[i + 1]
            elif tok == "--home":
                home_val = argv[i + 1]
            elif tok == "--config-file":
                config_file_val = argv[i + 1]
            elif tok == "--state-dir":
                state_dir_val = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--") and "=" in tok:
            flag, val = tok.split("=", 1)
            if flag in value_flags:
                if flag == "--node":
                    node_val = val
                elif flag == "--home":
                    home_val = val
                elif flag == "--config-file":
                    config_file_val = val
                elif flag == "--state-dir":
                    state_dir_val = val
                i += 1
                continue
        if tok == "upgrade":
            if node_val is not None and node_val.strip() not in ("", "local"):
                return None
            if node_val is None and (os.environ.get("HMUX_NODE") or os.environ.get("CPR_NODE")):
                return None
            return argv[i + 1 :], {
                "home_override": home_val,
                "config_file": config_file_val,
                "state_dir": state_dir_val,
                "explicit_local_node": node_val is not None and node_val.strip() == "local",
            }
        return None
    return None


if __name__ == "__main__":
    _fast = _extract_local_upgrade_argv(sys.argv[1:])
    if _fast is not None:
        _sub_argv, _fast_opts = _fast
        from harness_mux.upgrade import main as upgrade_main

        raise SystemExit(upgrade_main(_sub_argv, **_fast_opts))

from harness_mux.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
