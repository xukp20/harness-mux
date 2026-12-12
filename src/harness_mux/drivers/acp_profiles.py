"""Built-in and custom Agent Client Protocol (ACP) adapter profiles and zero-spawn probing."""
from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any

from ..config import ConfigUsageError, VALID_ACP_PERMISSION_POLICIES
from .base import HarnessNotInstalledError

DEFAULT_ACP_INIT_TIMEOUT = 15.0

# Built-in ACP profiles targeting agents without a dedicated zero-adapter native driver in hmux.
# Zero runtime npx/bunx/pnpx downloads: every profile resolves strictly to a local binary.
BUILTIN_ACP_PROFILES: dict[str, dict[str, Any]] = {
    "cursor": {
        "command": ["cursor-agent", "acp"],
        "permissionPolicy": "deny",
        "installHint": "Install Cursor Agent CLI (`cursor-agent`) or configure `drivers.acp.profiles.cursor` in config.json.",
    },
    "opencode": {
        "command": ["opencode", "acp"],
        "permissionPolicy": "deny",
        "installHint": "Install OpenCode CLI (`opencode`) or configure `drivers.acp.profiles.opencode` in config.json.",
    },
    "copilot": {
        "command": ["copilot", "--acp", "--stdio"],
        "permissionPolicy": "deny",
        "installHint": "Install GitHub Copilot CLI (`copilot`) or configure `drivers.acp.profiles.copilot` in config.json.",
    },
    "gemini-cli": {
        "command": ["gemini", "--acp"],
        "permissionPolicy": "deny",
        "installHint": "Install Gemini CLI (`gemini`) or configure `drivers.acp.profiles.gemini-cli` in config.json.",
    },
    "qwen": {
        "command": ["qwen", "--acp"],
        "permissionPolicy": "deny",
        "installHint": "Install Qwen Code CLI (`qwen`) or configure `drivers.acp.profiles.qwen` in config.json.",
    },
    "droid": {
        "command": ["droid", "exec", "--output-format", "acp"],
        "permissionPolicy": "deny",
        "installHint": "Install Factory Droid CLI (`droid`) or configure `drivers.acp.profiles.droid` in config.json.",
    },
}

_EDIT_SAFE_TOOL_KINDS = frozenset({"read", "search", "edit", "think", "fetch"})


def _resolve_command_binary(executable: str) -> tuple[str | None, list[str]]:
    """Pure filesystem / PATH lookup for an ACP executable (never spawns any process)."""
    raw = str(executable).strip()
    if not raw:
        return None, []
    searched: list[str] = [raw]
    # Check explicit path first if it contains a path separator or exists directly.
    p = Path(raw).expanduser()
    if p.is_file():
        return str(p.resolve()), searched
    which_hit = shutil.which(raw)
    if which_hit:
        return which_hit, searched
    return None, searched


def merged_acp_profiles(driver_config: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Return all built-in ACP profiles merged with user overrides from `drivers.acp.profiles`."""
    cfg = dict(driver_config or {})
    default_init_timeout = float(cfg.get("initTimeout") or DEFAULT_ACP_INIT_TIMEOUT)
    out: dict[str, dict[str, Any]] = {}
    for name, spec in BUILTIN_ACP_PROFILES.items():
        out[name] = {
            "name": name,
            "command": list(spec["command"]),
            "permissionPolicy": str(spec.get("permissionPolicy") or "deny"),
            "initTimeout": default_init_timeout,
            "env": {},
            "source": "builtin",
            "installHint": spec.get("installHint"),
        }
    raw_custom = cfg.get("profiles")
    if isinstance(raw_custom, dict):
        for name, spec in raw_custom.items():
            if not isinstance(spec, dict):
                continue
            base = out.get(name) or {}
            cmd = list(spec.get("command") or base.get("command") or [])
            if not cmd:
                continue
            out[name] = {
                "name": name,
                "command": cmd,
                "permissionPolicy": str(spec.get("permissionPolicy") or base.get("permissionPolicy") or "deny"),
                "initTimeout": float(spec.get("initTimeout") or base.get("initTimeout") or default_init_timeout),
                "env": dict(spec.get("env") or {}),
                "source": "config",
                "legacySetModel": spec.get("legacySetModel") is True,
                "mcpProfileNames": tuple(spec.get("mcpProfiles") or {}),
                "installHint": spec.get("installHint") or base.get("installHint")
                or f"Ensure ACP profile '{name}' command `{cmd[0]}` is installed and executable.",
            }
    return out


def resolve_acp_profile(
    agent_name: str | None,
    driver_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate an ACP agent profile name and resolve its local executable (zero runtime downloads)."""
    cfg = dict(driver_config or {})
    effective_name = (agent_name or "").strip() or str(cfg.get("defaultAgent") or "").strip()
    profiles = merged_acp_profiles(cfg)
    known = ", ".join(sorted(profiles))
    if not effective_name:
        raise ConfigUsageError(
            f"--harness acp requires --agent <profile> (known profiles: {known})"
        )
    profile = profiles.get(effective_name)
    if profile is None:
        raise ConfigUsageError(
            f"Unknown ACP agent profile '{effective_name}'; known profiles: {known}. "
            "Add custom profiles under `drivers.acp.profiles` in config.json."
        )
    cmd = list(profile["command"])
    binary, searched = _resolve_command_binary(cmd[0])
    if not binary:
        raise HarnessNotInstalledError(
            f"acp:{effective_name}",
            f"ACP agent '{effective_name}' binary '{cmd[0]}' is not installed or could not be found.",
            searched_paths=searched,
            install_hint=profile.get("installHint"),
        )
    return {
        **profile,
        "binary": binary,
        "args": cmd[1:],
    }


def probe_acp_profiles(driver_config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Zero-spawn filesystem availability check across all built-in and custom ACP profiles."""
    profiles = merged_acp_profiles(driver_config)
    rows: list[dict[str, Any]] = []
    for name in sorted(profiles):
        spec = profiles[name]
        cmd = list(spec["command"])
        binary, _ = _resolve_command_binary(cmd[0])
        rows.append({
            "name": name,
            "installed": bool(binary),
            "binary": binary,
            "command": cmd[:1] if spec.get("mcpProfileNames") else cmd,
            "source": spec["source"],
            "permissionPolicy": spec["permissionPolicy"],
        })
    return rows


def select_acp_permission_option(
    policy: str | None,
    tool_call: dict[str, Any] | None,
    options: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], str]:
    """Evaluate an ACP `session/request_permission` request deterministically without blocking.

    Returns `(outcome_payload, decision_label)` where `decision_label` is `"allowed"` or `"denied"`.
    """
    norm_policy = (policy or "deny").strip().lower()
    if norm_policy not in VALID_ACP_PERMISSION_POLICIES:
        norm_policy = "deny"

    opts = [o for o in (options or []) if isinstance(o, dict) and o.get("optionId")]
    by_kind: dict[str, str] = {}
    for opt in opts:
        kind = str(opt.get("kind") or "").strip().lower()
        oid = str(opt["optionId"])
        if kind and kind not in by_kind:
            by_kind[kind] = oid

    def _pick(preferred_kinds: tuple[str, ...]) -> str | None:
        for k in preferred_kinds:
            if k in by_kind:
                return by_kind[k]
        return None

    tool_kind = str((tool_call or {}).get("kind") or "").strip().lower()

    should_allow = False
    prefer_always = False
    if norm_policy in {"bypass", "allow-always"}:
        should_allow = True
        prefer_always = True
    elif norm_policy in {"auto", "allow-once"}:
        should_allow = True
        prefer_always = False
    elif norm_policy in {"accept-edits", "workspace-write"}:
        should_allow = tool_kind in _EDIT_SAFE_TOOL_KINDS
        prefer_always = False
    else:
        # "deny", "default", "plan" -> conservative deny
        should_allow = False

    if should_allow:
        # One-time policies (`allow-once`, `auto`, `accept-edits`, `workspace-write`) must NEVER
        # escalate to a remembered `allow_always` grant when `allow_once` is unavailable.
        preferred = ("allow_always", "allow_once") if prefer_always else ("allow_once",)
        chosen = _pick(preferred)
        if chosen is not None:
            return ({"outcome": "selected", "optionId": chosen}, "allowed")
        return ({"outcome": "cancelled"}, "denied")

    chosen_reject = _pick(("reject_once", "reject_always"))
    if chosen_reject is not None:
        return ({"outcome": "selected", "optionId": chosen_reject}, "denied")
    return ({"outcome": "cancelled"}, "denied")
