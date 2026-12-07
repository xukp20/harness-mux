"""Forward historical Python imports to Harness Mux."""
from importlib import import_module
import sys

from harness_mux import __version__

for _name in ("config", "gc", "inbox", "mail", "nodes", "presence", "rpc", "runtime", "state", "tasks", "transport"):
    _module = import_module(f"harness_mux.{_name}")
    sys.modules[f"{__name__}.{_name}"] = globals()[_name] = _module
