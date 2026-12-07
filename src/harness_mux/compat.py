"""Compatibility with pre-0.5 cpr entry points, settings and persisted state."""
from __future__ import annotations

import os
from pathlib import Path
import re


LEGACY_INSTALL_NAME = "codex-provider-runtime"
HOME_STATE_NAME = "provider-runtime"
RUNTIME_PREFIX = "cpr-"
REMOTE_COMMAND_FLAGS = ("--remote-command", "--remote-cpr")
LEGACY_REMOTE_COMMAND = "cpr"


def env_get(primary: str, legacy: str | None = None) -> str | None:
    """Read an HMUX setting, including explicit empty values, before its CPR alias."""
    if primary in os.environ:
        return os.environ[primary]
    return os.environ.get(legacy or ("CPR_" + primary.removeprefix("HMUX_")))


def legacy_config_path(base: Path) -> Path:
    return base / "cpr" / "config.json"


def get_remote_command(spec: dict):
    return spec.get("remoteCommand", spec.get("remoteCpr"))


def hmux_command_missing(stdout: bytes, stderr: bytes, returncode: int) -> bool:
    """Recognize shell lookup failures before any RPC could have been delivered."""
    if stdout.strip():
        return False
    diagnostic = stderr.decode("utf-8", errors="replace").strip().lower()
    if returncode == 127:
        return bool(re.fullmatch(r"(?:[^\n]*: )?hmux: (?:command )?not found", diagnostic)
                    or re.fullmatch(r"zsh: ?(?:[0-9]+: )?command not found: hmux", diagnostic)
                    or diagnostic.splitlines()[:1] == ["fish: unknown command: hmux"])
    if returncode in {1, 9009, 49}:
        return diagnostic.startswith("'hmux' is not recognized as an internal or external command") or (
            diagnostic.startswith("hmux : the term 'hmux' is not recognized")
            and "commandnotfoundexception" in diagnostic
        )
    return False


def main_cpr_compat(argv=None):
    from .cli import main

    return main(argv)


def external_message(sender: str, body: str) -> str:
    # Keep the attribution in task messages and request receipts stable.
    return f"[From {sender}, an external agent, via {LEGACY_INSTALL_NAME}.]\n\n{body}"
