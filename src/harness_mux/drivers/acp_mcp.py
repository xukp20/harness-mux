"""ACP approval provenance and target-local stdio MCP selection."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ..config import (
    ConfigUsageError,
    VALID_ACP_PERMISSION_POLICIES,
    VALID_DRIVER_PERMISSION_MODES,
    validate_drivers_config,
    validate_identifier,
)
from .acp_profiles import BUILTIN_ACP_PROFILES, resolve_acp_profile, select_acp_permission_option


def permission_info(
    *, agent: str, driver_config: dict, session: dict | None = None,
    permission_mode: str | None = None, agent_mode: str | None = None,
) -> dict:
    """Use the unmerged profile to distinguish explicit, built-in and filled-in deny."""
    session = session or {}
    candidates = []
    if permission_mode is not None:
        if not isinstance(permission_mode, str) or permission_mode not in VALID_DRIVER_PERMISSION_MODES:
            raise ConfigUsageError("Invalid ACP --permission-mode")
        candidates.append(("cli", permission_mode))
    if session.get("acpPermissionPolicy"):
        candidates.append(("session" if session.get("permission") else "session/legacy",
                           session["acpPermissionPolicy"]))
    profile = driver_config.get("profiles", {}).get(agent)
    if profile and profile.get("permissionPolicy"):
        candidates.append(("profile", profile["permissionPolicy"]))
    elif agent in BUILTIN_ACP_PROFILES:
        candidates.append(("builtin", BUILTIN_ACP_PROFILES[agent]["permissionPolicy"]))
    elif profile is not None:
        candidates.append(("profileDefault", "deny"))
    if driver_config.get("permissionMode"):
        candidates.append(("driver", driver_config["permissionMode"]))

    layers = [{"source": source, "policy": value if isinstance(value, str)
               and value in VALID_ACP_PERMISSION_POLICIES else "deny"} for source, value in candidates]
    winner = layers[0] if layers else {"source": "defaultDeny", "policy": "deny"}
    policy = winner["policy"]
    warnings = []
    if policy in {"bypass", "allow-always"}:
        warnings.append("broadPermission")
    if policy in {"workspace-write", "accept-edits"}:
        warnings.append("toolKindOnly")
    if any(layer["policy"] != policy for layer in layers[1:]):
        warnings.append("policyShadowed")
    deny = {"deny", "default", "plan"}
    if agent_mode in VALID_ACP_PERMISSION_POLICIES | {"edit"} and (agent_mode in deny) != (policy in deny):
        warnings.append("modePolicyMismatch")
    return {"effective": policy, "source": winner["source"], "profile": agent,
            "shadowed": layers[1:], "warningCodes": warnings}


def format_permission(info: dict) -> str:
    warnings = ", ".join(info["warningCodes"])
    return f"ACP permission {info['effective']} ({info['source']})" + (f" [{warnings}]" if warnings else "")


def permission_decision(info: dict, params: dict, *, active: bool, cancelled: bool) -> tuple[dict, dict | None]:
    """Return the request result and a separate safe event. Ignore historical requests."""
    if cancelled or not active:
        return {"outcome": {"outcome": "cancelled"}}, None
    tool = params.get("toolCall")
    options = params.get("options")
    if not isinstance(tool, dict) or not isinstance(options, list):
        return {"outcome": {"outcome": "cancelled"}}, None
    ids = [o.get("optionId") for o in options if isinstance(o, dict)]
    if (len(ids) != len(options) or not all(isinstance(i, str) and i.strip() for i in ids)
            or len(set(ids)) != len(ids)):
        return {"outcome": {"outcome": "cancelled"}}, None
    outcome, decision = select_acp_permission_option(info["effective"], tool, options)
    event = {"acpEvent": "permission_decision", "source": info["source"], "decision": decision}
    for key in ("kind", "toolCallId"):
        if isinstance(tool.get(key), str):
            event[key] = tool[key][:128]
    return {"outcome": outcome}, event


def profile_name(value: Any) -> str:
    if not isinstance(value, str) or value != value.strip():
        raise ConfigUsageError("Invalid MCP profile name")
    return validate_identifier(value, label="MCP profile name")


def _printable(value: Any) -> bool:
    return isinstance(value, str) and value.isprintable()


def validate_mcp_profiles(raw: Any) -> dict:
    """Validate local config without spawning, expanding variables or doing PATH lookup."""
    if not isinstance(raw, dict):
        raise ConfigUsageError("ACP mcpProfiles must be an object")
    profiles = {}
    for name, servers in raw.items():
        profile_name(name)
        if not isinstance(servers, list) or not servers:
            raise ConfigUsageError("An MCP profile requires a non-empty stdio server list")
        names = set()
        profiles[name] = []
        for server in servers:
            if not isinstance(server, dict) or server.keys() - {"name", "command", "args", "env"}:
                raise ConfigUsageError("Only ACP stdio server definitions are supported")
            ident = profile_name(server.get("name"))
            command = server.get("command")
            args, env = server.get("args", []), server.get("env", {})
            if ident in names:
                raise ConfigUsageError("Duplicate MCP server name")
            names.add(ident)
            if (not _printable(command) or not Path(command).is_absolute()
                    or command.startswith(("//", "\\\\")) or Path(command).suffix.lower() in {".cmd", ".bat"}):
                raise ConfigUsageError("MCP requires an absolute local executable path")
            if not isinstance(args, list) or not all(_printable(arg) for arg in args):
                raise ConfigUsageError("Invalid MCP stdio arguments")
            if not isinstance(env, dict) or not all(
                _printable(k) and k.strip() and "=" not in k and _printable(v) for k, v in env.items()
            ):
                raise ConfigUsageError("Invalid MCP stdio environment")
            profiles[name].append({"name": ident, "command": command, "args": list(args), "env": dict(env)})
    return profiles


def redact_profile(profile: dict) -> dict:
    """For config display. Omit whole definitions, even if validation failed."""
    result = {key: profile[key] for key in ("permissionPolicy", "initTimeout", "legacySetModel") if key in profile}
    if isinstance(profile.get("command"), list):
        result["command"] = profile["command"][:1]
    return result


def _revision(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _selected(path: Path, agent: str, name: str, command: list[str]) -> tuple[list[int], list]:
    # path and adapter command must both come from the administrator's target config.
    try:
        before = _revision(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        profile = validate_drivers_config(data["drivers"])["acp"]["profiles"][agent]
        servers = profile["mcpProfiles"][profile_name(name)]
        if profile["command"] != command or not command or before != _revision(path):
            raise ConfigUsageError("ACP profile changed")
        for server in servers:
            executable = Path(server["command"])
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise ConfigUsageError("Unusable MCP executable")
        return before, servers
    except (KeyError, ValueError, TypeError, RuntimeError, OSError):
        raise ConfigUsageError("MCP profile unavailable or changed on target") from None


def mcp_spec(name: str | None, *, trusted_path: Path, agent: str, command: list[str]) -> dict:
    """Non-secret fields for the private launch spec. Never accept them over RPC."""
    if name is None:
        return {}
    revision, _ = _selected(trusted_path, agent, name, command)
    return {"mcpProfile": name, "mcpConfigRevision": revision}


def worker_profile(spec: dict, binary: str) -> dict:
    """Recover adapter arguments locally, checking the dispatch revision before launch."""
    try:
        path = Path(spec["mcpConfigPath"])
        if _revision(path) != spec["mcpConfigRevision"]:
            raise ConfigUsageError("Changed configuration")
        data = json.loads(path.read_text(encoding="utf-8"))
        config = validate_drivers_config(data["drivers"])["acp"]
        profile = resolve_acp_profile(spec["agent"], config)
        if profile["binary"] != binary or _revision(path) != spec["mcpConfigRevision"]:
            raise ConfigUsageError("Changed adapter")
        return profile
    except (KeyError, ValueError, TypeError, RuntimeError, OSError):
        raise ConfigUsageError("MCP adapter unavailable or changed on target") from None


_SENSITIVE_KEY = re.compile(r"TOKEN|SECRET|KEY|PASS|AUTH|CRED|COOKIE|BEARER|PRIVATE|PWD|API", re.I)
_INLINE_CREDENTIAL = re.compile(
    r"""(?:authorization|bearer|token|api[-_]?key|secret|password)(?:\s*[:=]\s*|\s+)"""
    r"""(?:(?:bearer|basic)\s+)?["']?([^\s"',;&]+)""", re.I,
)


class AcpRedactor:
    """One credential set for the adapter and its servers, with independent text streams."""

    def __init__(self):
        self._sensitive: set[str] = set()
        self._tails: dict[str, str] = {}
        self._pattern = None

    def protect(self, args: list[str], env: dict[str, str], *, mcp: bool = False) -> None:
        self._sensitive.update(value for key, value in env.items()
                               if value and (len(value) >= 8 or _SENSITIVE_KEY.search(key)))
        for index, arg in enumerate(args):
            key, sep, value = arg.partition("=")
            if _SENSITIVE_KEY.search(key) or key in {"--header", "-H"}:
                if not sep and key.startswith("-") and index + 1 < len(args):
                    value = args[index + 1]
                # A standalone header can end in Base64 padding, not a key=value assignment.
                if value.strip("="):
                    self._sensitive.add(value)
                    if key in {"--header", "-H"}:
                        header_value = value.partition(":")[2].strip()
                        if header_value:
                            self._sensitive.add(header_value)
            # Adapters can echo just the token, without the header or auth scheme.
            self._sensitive.update(_INLINE_CREDENTIAL.findall(arg))
            if mcp:
                for part in (arg, arg.partition("=")[2], arg.partition(":")[2]):
                    if len(part.strip()) >= 8:
                        self._sensitive.add(part.strip())
        self._pattern = None

    def stderr(self, chunk: bytes) -> bytes:
        return b"" if self._sensitive else chunk

    def text_chunk(self, kind: str, text: str, *, final: bool = False) -> str:
        """Publish only text that cannot start a credential spanning the next frame."""
        if not self._sensitive:
            return text
        data = self._tails.pop(kind, "") + text
        if self._pattern is None:
            secrets = sorted(self._sensitive, key=len, reverse=True)
            self._pattern = re.compile("|".join(map(re.escape, secrets)))
        cut = len(data)
        if not final:
            for secret in self._sensitive:
                start = max(0, len(data) - len(secret) + 1)
                pos = data.find(secret[0], start, cut)
                while pos >= 0:
                    if secret.startswith(data[pos:]):
                        cut = pos
                        break
                    pos = data.find(secret[0], pos + 1, cut)

        # A full match starting before the cut can extend into the tentative tail.
        parts = []
        cursor = 0
        for match in self._pattern.finditer(data):
            if match.start() >= cut:
                break
            parts.extend((data[cursor:match.start()], "<redacted>"))
            cursor = match.end()
        parts.append(data[cursor:cut])
        if max(cursor, cut) < len(data):
            self._tails[kind] = data[max(cursor, cut):]
        return "".join(parts)

    def flush(self, *, interrupted: bool = False) -> dict[str, str]:
        # Each tail is already a proper prefix of at least one protected value.
        result = {}
        for kind in list(self._tails):
            if interrupted and len(self._tails[kind]) >= 8:
                self._tails.pop(kind)
                result[kind] = "<redacted>"
            else:
                result[kind] = self.text_chunk(kind, "", final=True)
        return result

    def public(self, value: str) -> str:
        """Scrub a complete display field before clipping it to a presentation limit."""
        return "<redacted>" if any(secret in value for secret in self._sensitive) else value

    def public_options(self, value: Any) -> Any:
        """Copy option data for display without modifying the live setter IDs or values."""
        if isinstance(value, list):
            return [self.public_options(item) for item in value]
        if isinstance(value, dict):
            result = {key: self.public_options(item) for key, item in value.items()}
            # Failure details use adapter-defined option IDs as keys.
            if isinstance(result.get("availableValues"), dict):
                result["availableValues"] = {self.public(k): v for k, v in result["availableValues"].items()}
            return result
        return self.public(value) if isinstance(value, str) else value


class McpServers(AcpRedactor):
    """Worker-only wire data. Never persist this object or adapter stderr."""

    def __init__(self, spec: dict, *, trusted_path: Path, agent: str, command: list[str],
                 env: dict[str, str] | None = None):
        self.name = spec.get("mcpProfile")
        self._path = trusted_path
        self._agent = agent
        self._command = command
        self._revision = spec.get("mcpConfigRevision")
        super().__init__()
        self.protect(command[1:], env or {})
        if "mcpProfile" in spec:
            profile_name(self.name)
        elif "mcpConfigRevision" in spec:
            raise ConfigUsageError("Missing MCP profile")

    def wire(self) -> list:
        if self.name is None:
            return []
        revision, servers = _selected(self._path, self._agent, self.name, self._command)
        if revision != self._revision:
            raise ConfigUsageError("MCP configuration changed since dispatch")
        wire = []
        for server in servers:
            env = server["env"]
            wire.append({**server, "env": [{"name": k, "value": v} for k, v in env.items()]})
            self.protect(server["args"], env, mcp=True)
        return wire

    def stderr(self, chunk: bytes) -> bytes:
        return b"" if self.name else super().stderr(chunk)
