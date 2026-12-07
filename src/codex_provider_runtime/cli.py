"""Forward the historical Python CLI module to Harness Mux."""
import sys

from harness_mux import cli

if __name__ == "__main__":
    raise SystemExit(cli.main_cpr_compat())

sys.modules[__name__] = cli
