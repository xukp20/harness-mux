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
    "accept-edits": "accept-edits",
    "acceptEdits": "accept-edits",
    "workspace-write": "accept-edits",
    "plan": "plan",
    "auto": "auto",
    "dontAsk": "auto",
    "bypass": "auto",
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

        # Real Agy 1.5.26+ emits {"event": "init"|"step_update"|"result"|"error", ...} with nested payloads;
        # also support flat {"type": ...} frames for backward compatibility.
        step_update = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else None
        result_obj = obj.get("result") if isinstance(obj.get("result"), dict) else None
        init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else None

        session_id = (
            obj.get("conversation_id")
            or obj.get("conversationId")
            or obj.get("session_id")
            or obj.get("sessionId")
            or (step_update.get("conversation_id") if step_update else None)
            or (result_obj.get("conversation_id") if result_obj else None)
            or (init_obj.get("conversation_id") if init_obj else None)
        )
        ftype = obj.get("event") or obj.get("type")

        if ftype in {"init", "system", "session"}:
            return {
                "kind": "system_event",
                "nativeSessionId": session_id,
                "summary": f"Agy session initialized ({session_id or 'ok'})",
            }

        if ftype == "step_update" and step_update is not None:
            step_type = str(step_update.get("step_type") or "").lower()
            state = str(step_update.get("state") or "").upper()
            delta = step_update.get("text_delta") or step_update.get("text") or step_update.get("content")
            if state in {"WAITING", "WAITING_FOR_INPUT", "PENDING_APPROVAL"}:
                return {
                    "kind": "waitingForInput",
                    "nativeSessionId": session_id,
                    "error": str(step_update.get("message") or "Agy waiting for input"),
                    "summary": str(step_update.get("message") or "Agy waiting for input")[:200],
                }
            if step_type in {"agent_response", "assistant", "message"} and isinstance(delta, str) and delta:
                return {
                    "kind": "assistant_delta",
                    "nativeSessionId": session_id,
                    "text": delta,
                    "summary": delta.strip()[:200] or "delta",
                }
            if session_id:
                return {
                    "kind": "system_event",
                    "nativeSessionId": session_id,
                    "summary": f"Agy step {step_type or 'update'} ({state or 'ok'})",
                }
            return None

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
            payload = result_obj if result_obj is not None else obj
            status = str(payload.get("status") or "").lower()
            is_err = bool(payload.get("is_error")) or status in {"error", "failed", "failure"}
            text = payload.get("response") or (payload.get("result") if not isinstance(payload.get("result"), dict) else None) or payload.get("text")
            if status == "permission_denied":
                return {
                    "kind": "permission_denied",
                    "nativeSessionId": session_id,
                    "error": str(payload.get("error") or text or "Permission denied"),
                    "summary": str(payload.get("error") or text or "Permission denied")[:200],
                }
            if status in {"waiting_for_input", "waitingforinput", "approval_required"}:
                return {
                    "kind": "waitingForInput",
                    "nativeSessionId": session_id,
                    "error": str(payload.get("error") or text or "Waiting for input"),
                    "summary": str(text or "Waiting for input")[:200],
                }
            if is_err:
                err = str(payload.get("error") or payload.get("message") or text or "Agy turn failed")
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
                "summary": (str(text).strip()[:200] if text else "Completed"),
            }

        if ftype == "error":
            err_obj = obj.get("error")
            if isinstance(err_obj, dict):
                err = str(err_obj.get("message") or err_obj.get("code") or err_obj)
            else:
                err = str(err_obj or obj.get("message") or "Agy error")
            return {
                "kind": "turn_failed",
                "nativeSessionId": session_id,
                "error": err,
                "summary": err[:200],
            }

        return None
