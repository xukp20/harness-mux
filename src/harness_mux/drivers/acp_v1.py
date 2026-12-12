"""ACP v1 wire lifecycle and argument hooks for the existing driver routes."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import time
from typing import Any

from .. import __version__
from ..config import ConfigUsageError
from ..runtime import RuntimeFailure
from .acp_mcp import McpServers, permission_decision, profile_name
from .acp_options import OptionFailure, OptionState, Request, preferences
from .base import UnsupportedCapabilityError

FEATURES = ("acpResumeV1", "acpConfigOptionsV1", "acpPolicyInfoV1", "acpMcpProfileV1")
_FIELDS = {"acp_mode": "acpMode", "acp_speed": "acpSpeed", "mcp_profile": "mcpProfile"}
_WRITES = {"v1.driver.create": "driver.create", "v1.driver.send": "driver.send"}


def add_parser(parser: argparse.ArgumentParser) -> None:
    """Extend either create or send without adding defaults to existing fingerprints."""
    parser.add_argument("--acp-mode", default=argparse.SUPPRESS, help="ACP session mode")
    parser.add_argument("--acp-speed", default=argparse.SUPPRESS, help="ACP speed value or true/false")
    parser.add_argument("--mcp-profile", default=argparse.SUPPRESS, help="Target ACP stdio profile for this turn")


def _validate(args: dict, *, create: bool) -> None:
    preferences(args)
    if args.get("mcpProfile") is not None:
        profile_name(args["mcpProfile"])
        if create and args.get("message") is None:
            raise ConfigUsageError("Select --mcp-profile on the first send or create with a message")


def run(args: argparse.Namespace, *, harness: str, message: str | None) -> dict:
    """Return only the new wire fields. Pass the resolved body, including --message-file."""
    fields = {wire: getattr(args, key) for key, wire in _FIELDS.items() if getattr(args, key, None) is not None}
    bare_send = args.command == "send" and harness == "__session_auto__"
    if (harness != "acp" and not bare_send) or args.command not in ("create", "send"):
        if fields:
            raise ConfigUsageError("ACP options require ACP create or send")
        return {}
    _validate({**fields, "effort": getattr(args, "effort", None), "model": getattr(args, "model", None),
               "message": message}, create=args.command == "create")
    return fields


def fingerprint_fields(args: dict) -> dict:
    """Extend the original model/policy fingerprint only with explicit new inputs."""
    return {key: args[key] for key in ("effort", *_FIELDS.values()) if args.get(key) is not None}


def required_features(args: dict) -> set[str]:
    required = set()
    if any(args.get(key) is not None for key in ("acpMode", "effort", "acpSpeed")):
        required.add("acpConfigOptionsV1")
    if args.get("mcpProfile") is not None:
        required.add("acpMcpProfileV1")
    return required


def remote_op(op: str, args: dict, capabilities: dict) -> str:
    required = required_features(args)
    if not required:
        return op
    if op not in _WRITES.values() or any(capabilities.get(key) is not True for key in required):
        raise ConfigUsageError("Remote node does not support the requested ACP options")
    return f"v1.{op}"


def handle_rpc(op: str, args: dict, *, harness: str, trusted_defaults: dict | None = None) -> dict:
    """Validate original op and resolved harness. Return extra driver kwargs only."""
    if harness != "acp":
        if op in _WRITES or any(args.get(k) is not None for k in _FIELDS.values()):
            raise ConfigUsageError("ACP options cannot target another driver")
        return {}
    # Accept only existing driver arguments and the three name/value fields.
    allowed = {
        "harness", "agent", "ephemeral", "sessionId", "session", "thread", "name", "provider",
        "archived", "title", "cwd", "model", "effort", "permissionMode", "mode", "consumer",
        "message", "wait", "timeout", "limit", "cursor", "turn", "stateDir", "busDir", "home",
        "configFile", "binary", "appSocket", "serviceTier", *_FIELDS.values(),
    }
    if args.keys() - allowed or args.get("harness") not in (None, "acp"):
        raise ConfigUsageError("Unexpected ACP request fields")
    if op == "driver.status":
        if required_features(args):
            raise ConfigUsageError("ACP status cannot change session options")
        return {}
    if op not in _WRITES and (op not in _WRITES.values() or required_features(args)):
        raise ConfigUsageError("Expected a supported ACP driver operation")
    defaults = trusted_defaults or {}
    if args.get("mcpProfile") is not None and any(
        args.get(k) is not None and args[k] != defaults.get(k)
        for k in ("configFile", "binary", "home", "appSocket", "stateDir", "busDir")
    ):
        raise ConfigUsageError("MCP selection requires the target's trusted configuration")
    _validate(args, create=_WRITES.get(op, op) == "driver.create")
    return {key: args[wire] for key, wire in _FIELDS.items() if args.get(wire) is not None}


def initialize_params() -> dict:
    return {"protocolVersion": 1, "clientCapabilities": {"session": {"configOptions": {"boolean": {}}}},
            "clientInfo": {"name": "harness-mux", "version": __version__}}


def _strings(data: dict, *keys: str) -> dict:
    return {k: data[k][:256] for k in keys if isinstance(data.get(k), str)}


def parse_initialize(result: dict, *, clock=time.time) -> dict:
    """Shared probe and worker parser. Tolerate omitted version as in the original probe."""
    if not isinstance(result, dict) or "error" in result:
        raise RuntimeFailure("Invalid ACP initialize result")
    version = result.get("protocolVersion", 1)
    if type(version) is not int or version != 1:
        raise RuntimeFailure("Incompatible ACP protocolVersion (expected 1)")
    caps = result.get("agentCapabilities")
    caps = caps if isinstance(caps, dict) else {}
    session = caps.get("sessionCapabilities")
    resume = isinstance(session, dict) and isinstance(session.get("resume"), dict)
    load = caps.get("loadSession") is True
    method = "session/resume" if resume else "session/load" if load else None
    info = result.get("agentInfo")
    public_caps = {"loadSession": load}
    if resume:
        public_caps["sessionCapabilities"] = {"resume": {}}
    return {
        "acpCapabilities": public_caps,
        "acpAgentInfo": _strings(info, "name", "title", "version") if isinstance(info, dict) else None,
        "singleTurnOnly": method is None,
        "acpRecovery": {"resume": resume, "loadSession": load, "method": method, "observedAt": clock()},
    }


def session_method(native_id: str | None, consumed: bool, handshake: dict) -> str:
    if native_id is None and not consumed:
        return "session/new"
    if not isinstance(native_id, str) or not native_id.strip():
        raise ConfigUsageError("Missing native ACP session ID. Create a new session or hand off explicitly")
    method = handshake["acpRecovery"]["method"]
    if method not in {"session/resume", "session/load"}:
        raise UnsupportedCapabilityError("acp", "multi_turn", "Single-turn ACP session. Create a new session or hand off")
    return method


def preflight_send(session: dict, *, lookup_receipt: Callable, probe: Callable) -> dict | None:
    """Call after fingerprint construction and before reservation or executable resolution."""
    replayed = lookup_receipt()
    if replayed is not None:
        return replayed
    native_id = session.get("nativeSessionId")
    consumed = int(session.get("turnCount") or 0) > 0
    if consumed and not native_id:
        raise ConfigUsageError("Missing native ACP session ID. Create a new session or hand off explicitly")
    if native_id and session.get("singleTurnOnly") is True:
        session_method(native_id, consumed, parse_initialize(probe()))
    return None


_METADATA = {"available_commands_update", "config_option_update", "current_mode_update"}


class AcpCancelled(Exception):
    """Cancellation between requests. The transport handles cancellation in flight."""


class AcpTurn:
    """Single-use state owned by the worker's synchronous JSON-RPC dispatch loop."""

    def __init__(self, *, native_id: str | None = None, consumed: bool = False,
                 legacy_set_model: bool = False, mcp: McpServers | None = None, clock=time.time):
        self.native_id = native_id
        self.consumed = consumed
        self.clock = clock
        self.mcp = mcp
        self.phase = "initialize"
        self.failed_phase = None
        self.prompt_sent = False
        self.handshake = {"acpRecovery": None, "singleTurnOnly": None}
        self.config = OptionState(legacy_set_model=legacy_set_model, clock=clock)
        self.commands = None
        self.tools: dict[str, dict] = {}
        self.plan = None
        self.ignored = 0
        self._pending: dict[tuple[str, str], dict] = {}
        self.failure = None

    def public(self, value: Any) -> Any:
        return self.mcp.public(value) if self.mcp else value

    def snapshot(self) -> dict:
        return self.public({
            **self.handshake, **self.config.snapshot(), "nativeSessionId": self.native_id,
            "acpAvailableCommands": self.commands, "acpPlan": self.plan, "acpTools": list(self.tools.values()),
            "acpIgnoredUpdates": self.ignored, "acpPhase": self.phase, "acpFailedPhase": self.failed_phase,
            "promptSent": self.prompt_sent, "acpConfigFailure": self.failure,
        })

    def permission(self, params: dict, info: dict, *, cancelled: bool) -> tuple[dict, dict | None]:
        active = self.phase == "prompt" and self.native_id is not None and params.get("sessionId") == self.native_id
        result, event = permission_decision(info, params, active=active, cancelled=cancelled)
        return result, self.public(event)

    def _metadata(self, kind: str, update: dict) -> None:
        if kind == "available_commands_update":
            rows = update.get("availableCommands")
            if isinstance(rows, list):
                self.commands = [_strings(row, "name", "description") for row in rows[:128]
                                 if isinstance(row, dict) and isinstance(row.get("name"), str)]
        elif kind == "config_option_update":
            if "configOptions" not in update:
                raise RuntimeFailure("Missing ACP configOptions in update")
            self.config.observe({"configOptions": update["configOptions"]}, kind)
        else:
            self.config.observe({"currentModeId": update.get("currentModeId")}, kind)

    def update(self, params: dict) -> dict | None:
        """Return only live, projected updates for the existing event/text collector."""
        sid, update = params.get("sessionId"), params.get("update")
        if (self.phase == "terminal" or not isinstance(sid, str) or not sid.strip()
                or not isinstance(update, dict) or (self.native_id is not None and sid != self.native_id)):
            self.ignored += 1
            return None
        kind = update.get("sessionUpdate") or update.get("type")
        if not isinstance(kind, str):
            self.ignored += 1
            return None
        if kind in _METADATA:
            if self.native_id is not None:
                self._metadata(kind, update)
            elif self.phase == "new" and len(sid) <= 512 and (
                (sid, kind) in self._pending or len(self._pending) < 12
            ):
                self._pending.pop((sid, kind), None)
                self._pending[sid, kind] = update
            else:
                self.ignored += 1
            return None
        if self.phase != "prompt":
            self.ignored += 1
            return None
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
                text = content["text"]
                if self.mcp:
                    text = self.mcp.text_chunk(kind, text)
                return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}
        elif kind in {"tool_call", "tool_call_update"}:
            ident = update.get("toolCallId")
            if isinstance(ident, str) and 0 < len(ident) <= 256:
                if ident not in self.tools and len(self.tools) >= 128:
                    self.tools.pop(next(iter(self.tools)))
                tool = self.tools.setdefault(ident, {"toolCallId": ident})
                tool.update(_strings(update, "title", "kind", "status"))
                return self.public({"sessionUpdate": kind, **tool})
        elif kind == "plan" and isinstance(update.get("entries"), list):
            self.plan = [_strings(row, "content", "priority", "status") for row in update["entries"][:128]
                         if isinstance(row, dict)]
            return None
        self.ignored += 1
        return None

    def execute(self, request: Request, *, cwd: str, message: str | None, args: dict,
                publish: Callable[[dict], None] | None = None,
                cancelled: Callable[[], bool] | None = None) -> dict:
        """Request returns ACP result objects in order. Transport owns deadlines and cancellation."""
        if self.phase != "initialize":
            raise RuntimeFailure("ACP turn already used")

        def call(method: str, params: dict) -> dict:
            if cancelled and cancelled():
                raise AcpCancelled("ACP turn cancelled before dispatch")
            if method == "session/prompt":
                self.prompt_sent = True
            return request(method, params)

        try:
            targets = preferences(args)
            profile = self.mcp.name if self.mcp else None
            if args.get("mcpProfile") is not None and args["mcpProfile"] != profile:
                raise ConfigUsageError("ACP MCP profile was not authorized for this turn")
            if message is None and (self.native_id is not None or self.consumed or profile):
                raise ConfigUsageError("Only a new ACP session without MCP can be probed")
            self.handshake = parse_initialize(call("initialize", initialize_params()), clock=self.clock)
            if publish:
                publish(self.snapshot())
            if message is None:
                return {**self.handshake, "acpPending": targets, "promptSent": False}
            method = session_method(self.native_id, self.consumed, self.handshake)
            self.phase = method.split("/")[1]
            params = {"cwd": cwd, "mcpServers": self.mcp.wire() if self.mcp else []}
            if self.native_id is not None:
                params["sessionId"] = self.native_id
            result = call(method, params)
            if not isinstance(result, dict) or "error" in result:
                raise RuntimeFailure(f"Invalid ACP {method} result")
            sid = result.get("sessionId", self.native_id)
            if not isinstance(sid, str) or not sid.strip() or (self.native_id is not None and sid != self.native_id):
                raise RuntimeFailure(f"Invalid ACP {method} sessionId")
            self.native_id = sid
            for (pending_id, kind), update in self._pending.items():
                if pending_id == sid:
                    self._metadata(kind, update)
                else:
                    self.ignored += 1
            self._pending.clear()
            self.config.observe(result, method)
            if publish:
                publish(self.snapshot())
            self.phase = "configure"
            self.config.configure(sid, targets, call)
            self.phase = "prompt"
            result = call("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": message}]})
            if not isinstance(result, dict) or "error" in result:
                raise RuntimeFailure("Invalid ACP prompt result")
            return self.public({k: result[k] for k in ("stopReason", "truncated", "completionWarning")
                                if isinstance(result.get(k), (str, bool))})
        except Exception as exc:
            self.failed_phase = self.phase
            if isinstance(exc, OptionFailure):
                self.failure = self.public(exc.details)
                exc.details = self.failure
            elif (self.mcp and self.mcp.name and not isinstance(exc, AcpCancelled)
                  and self.public(str(exc)) != str(exc)):
                raise RuntimeFailure(f"ACP {self.phase} failed (adapter details redacted)") from None
            raise
        finally:
            self._pending.clear()
            self.phase = "terminal"
