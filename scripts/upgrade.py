#!/usr/bin/env python3
"""Standalone pure-stdlib entrypoint for `hmux upgrade` (avoids loading C extensions on Windows)."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]

from harness_mux.upgrade import main


if __name__ == "__main__":
    raise SystemExit(main())
