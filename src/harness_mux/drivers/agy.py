"""AgyDriver: Layer 1 detached-CLI driver for Antigravity (`agy --output-format stream-json ... -p <prompt>`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .base import DriverCapabilities
from .detached import DetachedCliDriver

_AGY_PERMISSION_MODE_MAP = {
    "default": "accept-edits",
    "acceptEdits": "accept-edits",
    "plan": "plan",
    "auto": "auto",
    "dontAsk": "auto",
    "bypassPermissions": "auto",
}


class AgyDriver(DetachedCliDriver):
    """Independent Antigravity (`agy`) driver — does NOT fall back to Google `gemini` CLI."""

    name = "agy"
    env_binary_var = "HMUX_AGY_BINARY"
    install_hint = (
        "Install Antigravity CLI (`agy`) or set `HMUX_AGY_BINARY` / "
        "`hmux config set --driver-binary agy=<path>`."
    )
    prompt_delivery = "argv"
    prompt_flag = "-p"
    capabilities = DriverCapabilities(
        harness="agy",
        transport="detached-cli",
        supports_create=True,
        supports_send=True,
        supports_read=True,
        supports_status=True,
        supports_list=True,
        supports_interrupt=True,
        supports_fork=False,
        supports_multi_provider=False,
        supports_model=True,
        supports_effort=True,
        supports_permission_mode=True,
        supports_native_agents=False,
    )

    def candidate_binary_paths(self) -> list[Path]:
        home = Path.home()
        if os.name == "nt":
            out = [home / ".local" / "bin" / "agy.exe"]
            local_app = os.environ.get("LOCALAPPDATA")
            if local_app:
                out.append(Path(local_app) / "agy" / "bin" / "agy.exe")
                out.append(Path(local_app) / "Programs" / "Antigravity" / "bin" / "agy.exe")
            return out
        return [
            home / ".local" / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
        ]

    def native_storage_root(self) -> str | None:
        return str((Path.home() / ".gemini" / "antigravity").resolve())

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
        # `--output-format stream-json` MUST precede `-p <prompt>` on `agy` CLI.
        args = ["--output-format", "stream-json"]
        if not is_first_turn and session.get("nativeSessionId"):
            args.extend(["--resume", str(session["nativeSessionId"])])
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["--effort", effort])
        if permission_mode:
            mapped = _AGY_PERMISSION_MODE_MAP.get(permission_mode, "accept-edits")
            args.extend(["--mode", mapped])
        return args

    @staticmethod
    def parse_frame(raw_line: str) -> dict[str, Any] | None:
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None

        session_id = obj.get("session_id") or obj.get("sessionId") or obj.get("conversation_id") or obj.get("conversationId")
        ftype = obj.get("type")

        if ftype in {"init", "system", "session"}:
            return {
                "kind": "system_event",
                "nativeSessionId": session_id,
                "summary": f"Agy session initialized ({session_id or 'ok'})",
            }

        if ftype in {"message", "assistant", "delta"}:
            role = obj.get("role")
            if role and role != "assistant":
                return None
            text = obj.get("content") or obj.get("text") or obj.get("delta")
            if isinstance(text, list):
                text = "\n".join(
                    str(b.get("text")) for b in text if isinstance(b, dict) and b.get("text")
                )
            if isinstance(text, str) and text.strip():
                return {
                    "kind": "assistant_delta" if ftype == "delta" or obj.get("delta") else "assistant_message",
                    "nativeSessionId": session_id,
                    "text": text,
                    "summary": text.strip()[:200],
                }
            return None

        if ftype == "permission_denied" or obj.get("status") == "permission_denied":
            err = str(obj.get("error") or obj.get("message") or "Agy permission denied")
            return {
                "kind": "permission_denied",
                "nativeSessionId": session_id,
                "error": err,
                "summary": err[:200],
            }

        if ftype == "result":
            status = str(obj.get("status") or "").lower()
            is_err = bool(obj.get("is_error")) or status in {"error", "failed"}
            text = obj.get("response") or obj.get("result") or obj.get("text")
            if status == "permission_denied":
                return {
                    "kind": "permission_denied",
                    "nativeSessionId": session_id,
                    "error": str(obj.get("error") or text or "Permission denied"),
                    "summary": str(obj.get("error") or text or "Permission denied")[:200],
                }
            if status in {"waiting_for_input", "waitingforinput", "approval_required"}:
                return {
                    "kind": "waitingForInput",
                    "nativeSessionId": session_id,
                    "error": str(obj.get("error") or text or "Waiting for input"),
                    "summary": str(text or "Waiting for input")[:200],
                }
            if is_err:
                err = str(obj.get("error") or text or "Agy turn failed")
                return {
                    "kind": "turn_failed",
                    "nativeSessionId": session_id,
                    "error": err,
                    "summary": err[:200],
                }
            return {
                "kind": "turn_completed",
                "nativeSessionId": session_id,
                "text": str(text) if text else None,
                "summary": (str(text)[:200] if text else "Completed"),
            }

        if ftype == "error":
            err = str(obj.get("error") or obj.get("message") or "Agy error")
            return {
                "kind": "turn_failed",
                "nativeSessionId": session_id,
                "error": err,
                "summary": err[:200],
            }

        return None
