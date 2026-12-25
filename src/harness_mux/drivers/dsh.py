"""DshDriver: Layer 1 detached-CLI driver for Dsh (`dsh --profile headless --json ... -`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
import uuid

from .base import DriverCapabilities
from .detached import DetachedCliDriver


_DSH_PERMISSION_MODE_MAP: dict[str, str | None] = {
    "default": None,  # Omit --permission-mode so DSH uses its configured profile default
    "plan": "read-only",
    "accept-edits": "workspace-write",
    "workspace-write": "workspace-write",
    "auto": "full-access",
    "bypass": "full-access",
}


def dsh_home() -> Path:
    """Match the DSH launcher, which ignores a blank DSH_HOME override."""
    configured = os.environ.get("DSH_HOME", "")
    return Path(configured).expanduser().absolute() if configured.strip() else Path.home() / ".dsh"


class DshDriver(DetachedCliDriver):
    name = "dsh"
    env_binary_var = "HMUX_DSH_BINARY"
    install_hint = (
        "Install `dsh` CLI or set `HMUX_DSH_BINARY` / "
        "`hmux config set --driver-binary dsh=<path>`."
    )
    prompt_delivery = "stdin"
    capabilities = DriverCapabilities(
        harness="dsh",
        transport="detached-cli",
        supports_create=True,
        supports_send=True,
        supports_read=True,
        supports_status=True,
        supports_list=True,
        supports_interrupt=True,
        supports_fork=False,
        supports_multi_provider=False,
        supports_model=False,
        supports_effort=False,
        supports_permission_mode=True,
        supports_native_agents=False,
    )

    def candidate_binary_paths(self) -> list[Path]:
        home = Path.home()
        if os.name == "nt":
            return [
                home / ".local" / "bin" / "dsh.exe",
                home / ".cargo" / "bin" / "dsh.exe",
            ]
        return [
            home / ".local" / "bin" / "dsh",
            home / ".cargo" / "bin" / "dsh",
            Path("/opt/homebrew/bin/dsh"),
            Path("/usr/local/bin/dsh"),
        ]

    def native_storage_root(self) -> str | None:
        return str(dsh_home().resolve())

    def initial_native_session_id(self, session_id: str) -> str | None:
        # DSH rejects unknown --session-id on first turn; omit it so DSH mints a fresh Session ID
        # and emits it in {"type":"session","sessionId":"session-..."}.
        return None

    def build_cli_args(
        self,
        *,
        session: dict[str, Any],
        is_first_turn: bool,
        fork_from_native_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
    ) -> list[str]:
        args = ["--profile", "headless", "--json"]
        if not is_first_turn and session.get("nativeSessionId"):
            args.extend(["--session-id", str(session["nativeSessionId"])])
        if permission_mode:
            mapped = _DSH_PERMISSION_MODE_MAP.get(permission_mode, permission_mode)
            if mapped:
                args.extend(["--permission-mode", mapped])
        # Trailing `-` reads binary UTF-8 LF prompt from stdin (strictly isolated from argv).
        args.append("-")
        return args

    @staticmethod
    def parse_frame(raw_line: str) -> dict[str, Any] | None:
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None

        session_id = obj.get("session_id") or obj.get("sessionId")
        ftype = obj.get("type") or obj.get("event")

        if ftype in {"session", "init", "start"}:
            return {
                "kind": "system_event",
                "nativeSessionId": session_id,
                "summary": "Dsh session started",
            }

        if ftype in {"assistant", "message", "delta", "text"}:
            text = obj.get("text") or obj.get("content") or obj.get("delta")
            if isinstance(text, str) and text.strip():
                return {
                    "kind": "assistant_delta" if ftype == "delta" else "assistant_message",
                    "nativeSessionId": session_id,
                    "text": text,
                    "summary": text.strip()[:200],
                }
            return None

        if ftype == "permission_denied" or obj.get("status") == "permission_denied":
            err = str(obj.get("error") or obj.get("message") or "Dsh permission denied")
            return {
                "kind": "permission_denied",
                "nativeSessionId": session_id,
                "error": err,
                "summary": err[:200],
            }

        if ftype in {"approval_required", "waiting_for_input", "waitingForInput"}:
            err = str(obj.get("message") or obj.get("error") or "Dsh waiting for input")
            return {
                "kind": "waitingForInput",
                "nativeSessionId": session_id,
                "error": err,
                "summary": err[:200],
            }

        if ftype == "final":
            reason = obj.get("reason") if isinstance(obj.get("reason"), dict) else {}
            rkind = str(reason.get("kind") or "").lower()
            text = obj.get("text") or obj.get("result") or obj.get("output")
            if rkind == "error":
                err_obj = reason.get("error")
                if isinstance(err_obj, dict):
                    err = str(err_obj.get("message") or err_obj.get("code") or err_obj)
                else:
                    err = str(err_obj or obj.get("error") or "Dsh turn failed")
                if "permission" in err.lower() or "denied" in err.lower():
                    return {
                        "kind": "permission_denied",
                        "nativeSessionId": session_id,
                        "error": err,
                        "summary": err[:200],
                    }
                return {
                    "kind": "turn_failed",
                    "nativeSessionId": session_id,
                    "error": err,
                    "summary": err[:200],
                }
            if rkind in {"permission_denied", "denied"}:
                err = str(reason.get("message") or "Dsh permission denied")
                return {
                    "kind": "permission_denied",
                    "nativeSessionId": session_id,
                    "error": err,
                    "summary": err[:200],
                }
            if rkind in {"approval_required", "waiting_for_input"}:
                err = str(reason.get("message") or "Dsh waiting for input")
                return {
                    "kind": "waitingForInput",
                    "nativeSessionId": session_id,
                    "error": err,
                    "summary": err[:200],
                }
            return {
                "kind": "turn_completed",
                "nativeSessionId": session_id,
                "text": str(text) if text else None,
                "summary": (str(text).strip()[:200] if text else "Completed"),
            }

        if ftype in {"result", "done", "completed"}:
            if obj.get("is_error") or obj.get("error") or obj.get("status") in {"failed", "error"}:
                err = str(obj.get("error") or obj.get("message") or "Dsh turn failed")
                return {
                    "kind": "turn_failed",
                    "nativeSessionId": session_id,
                    "error": err,
                    "summary": err[:200],
                }
            text = obj.get("result") or obj.get("text") or obj.get("output")
            return {
                "kind": "turn_completed",
                "nativeSessionId": session_id,
                "text": str(text) if text else None,
                "summary": (str(text)[:200] if text else "Completed"),
            }

        if ftype == "error":
            err = str(obj.get("error") or obj.get("message") or "Dsh error")
            return {
                "kind": "turn_failed",
                "nativeSessionId": session_id,
                "error": err,
                "summary": err[:200],
            }

        return None
