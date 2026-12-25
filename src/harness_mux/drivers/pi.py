"""PiDriver: Layer 1 detached-CLI driver for Pi (`pi -p --mode json --session <id>`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
import uuid

from ..harnesses.base import home_path
from .base import DriverCapabilities
from .detached import DetachedCliDriver, native_title


class PiDriver(DetachedCliDriver):
    name = "pi"
    env_binary_var = "HMUX_PI_BINARY"
    install_hint = (
        "Install Pi CLI (`npm i -g @mariozechner/pi-coding-agent`) "
        "or set `HMUX_PI_BINARY` / `hmux config set --driver-binary pi=<path>`."
    )
    prompt_delivery = "stdin"
    capabilities = DriverCapabilities(
        harness="pi",
        transport="detached-cli",
        supports_create=True,
        supports_send=True,
        supports_read=True,
        supports_status=True,
        supports_list=True,
        supports_interrupt=True,
        supports_fork=True,
        supports_multi_provider=True,
        supports_model=True,
        supports_effort=True,
        supports_permission_mode=False,
        supports_native_agents=False,
    )

    def candidate_binary_paths(self) -> list[Path]:
        home = Path.home()
        if os.name == "nt":
            appdata = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
            return [home / ".local" / "bin" / "pi.exe", appdata / "npm" / "pi.cmd"]
        return [
            home / ".local" / "bin" / "pi",
            Path("/opt/homebrew/bin/pi"),
            Path("/usr/local/bin/pi"),
        ]

    def native_storage_root(self) -> str | None:
        agent = home_path("PI_CODING_AGENT_DIR", ".pi", "agent").resolve()
        # Preserve the lock namespace of existing default-profile sessions.
        default = Path.home() / ".pi"
        return str(default.resolve() if agent == (default / "agent").resolve() else agent)

    def initial_native_session_id(self, session_id: str) -> str | None:
        # Omit --session on first turn so Pi (both 0.73.x and 1.8.x) mints its own session UUID
        # and emits it in {"type":"session","id":"..."}.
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
        args = ["-p", "--mode", "json"]
        if fork_from_native_id:
            args.extend(["--fork", fork_from_native_id])
        elif not is_first_turn and session.get("nativeSessionId"):
            # `--session <id>` works across both Pi 0.73.x and Pi 1.8.x (unlike newer-only `--session-id`).
            args.extend(["--session", str(session["nativeSessionId"])])
        if is_first_turn and (title := native_title(session)):
            args.extend(["--name", title])
        if provider:
            args.extend(["--provider", provider])
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["--thinking", effort])
        return args

    @staticmethod
    def _extract_message_text(msg: Any) -> str:
        if isinstance(msg, str):
            return msg.strip()
        if not isinstance(msg, dict):
            return ""
        content = msg.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    parts.append(str(block["text"]))
            return "\n".join(parts).strip()
        return ""

    @staticmethod
    def parse_frame(raw_line: str) -> dict[str, Any] | None:
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None

        session_id = obj.get("sessionId") or obj.get("session_id") or obj.get("id") if obj.get("type") == "session" else (obj.get("sessionId") or obj.get("session_id"))
        ftype = obj.get("type")

        if ftype == "session":
            return {
                "kind": "system_event",
                "nativeSessionId": obj.get("id") or session_id,
                "summary": "Pi session initialized",
            }

        if ftype == "message_end":
            msg = obj.get("message") or {}
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = PiDriver._extract_message_text(msg)
                if text:
                    return {
                        "kind": "assistant_message",
                        "nativeSessionId": session_id,
                        "text": text,
                        "summary": text[:200],
                    }
            return None

        if ftype == "message_update":
            delta = obj.get("assistantMessageEvent") or {}
            if isinstance(delta, dict) and delta.get("type") == "text_delta" and delta.get("delta"):
                text = str(delta["delta"])
                return {
                    "kind": "assistant_delta",
                    "nativeSessionId": session_id,
                    "text": text,
                    "summary": text[:200],
                }
            return None

        if ftype in {"agent_end", "turn_end"}:
            if obj.get("error") or obj.get("isError"):
                err = str(obj.get("error") or "Pi turn failed")
                return {
                    "kind": "turn_failed",
                    "nativeSessionId": session_id,
                    "error": err,
                    "summary": err[:200],
                }
            text = ""
            messages = obj.get("messages")
            if isinstance(messages, list):
                for m in reversed(messages):
                    if isinstance(m, dict) and m.get("role") == "assistant":
                        text = PiDriver._extract_message_text(m)
                        if text:
                            break
            if not text and isinstance(obj.get("message"), dict):
                text = PiDriver._extract_message_text(obj["message"])
            return {
                "kind": "turn_completed",
                "nativeSessionId": session_id,
                "text": text or None,
                "summary": (text[:200] if text else "Completed"),
            }

        if ftype == "error":
            err = str(obj.get("error") or obj.get("message") or "Pi error")
            return {
                "kind": "turn_failed",
                "nativeSessionId": session_id,
                "error": err,
                "summary": err[:200],
            }

        return None
