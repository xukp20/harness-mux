"""ClaudeDriver: Layer 1 detached-CLI driver for Claude Code (`claude -p --output-format stream-json`)."""
from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from ..harnesses.base import home_path
from .base import DriverCapabilities
from .detached import DetachedCliDriver, native_title


_CLAUDE_PERMISSION_MODE_MAP = {
    "default": "default",
    "accept-edits": "acceptEdits",
    "workspace-write": "acceptEdits",
    "plan": "plan",
    "auto": "dontAsk",
    "bypass": "bypassPermissions",
}


class ClaudeDriver(DetachedCliDriver):
    name = "claude"
    env_binary_var = "HMUX_CLAUDE_BINARY"
    install_hint = (
        "Install Claude Code CLI (`npm i -g @anthropic-ai/claude-code` or VS Code extension) "
        "or set `HMUX_CLAUDE_BINARY` / `hmux config set --driver-binary claude=<path>`."
    )
    prompt_delivery = "stdin"
    capabilities = DriverCapabilities(
        harness="claude",
        transport="detached-cli",
        supports_create=True,
        supports_send=True,
        supports_read=True,
        supports_status=True,
        supports_list=True,
        supports_interrupt=True,
        supports_fork=True,
        supports_multi_provider=False,
        supports_model=True,
        supports_effort=False,
        supports_permission_mode=True,
        supports_native_agents=True,
    )

    def candidate_binary_paths(self) -> list[Path]:
        home = Path.home()
        name = "claude.exe" if os.name == "nt" else "claude"
        candidates = [home / ".local" / "bin" / name]
        if os.name != "nt":
            candidates.extend([Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude"),
                               Path("/usr/bin/claude")])
        # The official VS Code extension also ships a native CLI on macOS and Linux.
        ext_dir = home / ".vscode" / "extensions"
        versions = []
        with suppress(OSError):
            for folder in ext_dir.glob("anthropic.claude-code-*"):
                match = re.fullmatch(r"anthropic\.claude-code-(\d+\.\d+\.\d+)(?:-[\w.-]+)?", folder.name)
                if match:
                    version = tuple(int(n) for n in match[1].split("."))
                    versions.append((version, folder / "resources" / "native-binary" / name))
        candidates.extend(path for _, path in sorted(versions, reverse=True))
        return candidates

    def native_storage_root(self) -> str | None:
        return str(home_path("CLAUDE_CONFIG_DIR", ".claude").resolve())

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
        args = ["-p", "--output-format", "stream-json", "--verbose"]
        if fork_from_native_id:
            args.extend(["--resume", fork_from_native_id, "--fork-session"])
        elif not is_first_turn and session.get("nativeSessionId"):
            args.extend(["--resume", str(session["nativeSessionId"])])
        elif is_first_turn and (title := native_title(session)):
            args.extend(["--name", title])
        if model:
            args.extend(["--model", model])
        if permission_mode:
            mapped = _CLAUDE_PERMISSION_MODE_MAP.get(permission_mode, permission_mode)
            args.extend(["--permission-mode", mapped])
        return args

    def discover_native_agents(self) -> list[dict[str, Any]]:
        """Read-only discovery of configured Claude agents (`claude agents`)."""
        binary, _ = self.resolve_binary()
        if not binary:
            return []
        try:
            proc = subprocess.run(
                [binary, "agents"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        except Exception:
            return []
        if proc.returncode != 0:
            return []
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        with suppress(json.JSONDecodeError):
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        agents = []
        for line in raw.splitlines():
            cleaned = line.strip()
            if cleaned and not cleaned.startswith("#"):
                agents.append({"raw": cleaned})
        return agents

    @staticmethod
    def parse_frame(raw_line: str) -> dict[str, Any] | None:
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            # Strict stderr isolation handles CLI warnings; ignore non-JSON stdout noise safely.
            return None
        if not isinstance(obj, dict):
            return None

        session_id = obj.get("session_id") or obj.get("sessionId")
        ftype = obj.get("type")

        if ftype == "system":
            return {
                "kind": "system_event",
                "nativeSessionId": session_id,
                "summary": f"Claude session initialized ({obj.get('subtype') or 'init'})",
                "payload": {"subtype": obj.get("subtype"), "model": obj.get("model")},
            }

        if ftype == "assistant":
            msg = obj.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            texts: list[str] = []
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                        texts.append(str(block["text"]))
            elif isinstance(content, str):
                texts.append(content)
            joined = "\n".join(texts).strip()
            if joined:
                return {
                    "kind": "assistant_message",
                    "nativeSessionId": session_id,
                    "text": joined,
                    "summary": joined[:200],
                }
            return {"kind": "system_event", "nativeSessionId": session_id, "summary": "assistant frame"} if session_id else None

        if ftype == "result":
            is_error = bool(obj.get("is_error"))
            denials = obj.get("permission_denials") or []
            result_text = obj.get("result")
            subtype = str(obj.get("subtype") or "")
            if denials or "permission" in subtype.lower():
                return {
                    "kind": "permission_denied",
                    "nativeSessionId": session_id,
                    "text": str(result_text) if result_text else None,
                    "error": f"Permission denied ({len(denials)} denial(s))" if denials else str(result_text or subtype),
                    "summary": str(result_text or "Permission denied")[:200],
                }
            if subtype in {"waiting_for_input", "input_required", "approval_required"}:
                return {
                    "kind": "waitingForInput",
                    "nativeSessionId": session_id,
                    "text": str(result_text) if result_text else None,
                    "error": str(result_text or "Claude is waiting for interactive input"),
                    "summary": str(result_text or "Waiting for input")[:200],
                }
            if is_error:
                return {
                    "kind": "turn_failed",
                    "nativeSessionId": session_id,
                    "text": str(result_text) if result_text else None,
                    "error": str(result_text or subtype or "Claude turn failed"),
                    "summary": str(result_text or "Claude turn failed")[:200],
                }
            return {
                "kind": "turn_completed",
                "nativeSessionId": session_id,
                "text": str(result_text) if result_text else None,
                "summary": str(result_text or "Completed")[:200],
            }

        return None
