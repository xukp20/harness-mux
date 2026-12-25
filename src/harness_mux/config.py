"""Persistent user-level configuration for Harness Mux state/bus resolution and multi-node registry."""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import shlex
import socket

from .state import HOME_STATE_NAME, FileLock, atomic_json, check_config_env, env_get


_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RESERVED_NODE_NAMES = frozenset({"local", "all"})
_VALID_TRANSPORTS = frozenset({"ssh"})
_VALID_REMOTE_OS = frozenset({"auto", "posix", "windows"})
_FORBIDDEN_SSH_OPTION_KEYS = frozenset({
    "proxycommand",
    "localcommand",
    "permitlocalcommand",
    "knownhostscommand",
    "remotecommand",
})
_FORBIDDEN_SSH_OPTION_PAIRS = (
    ("stricthostkeychecking", "no"),
    ("stricthostkeychecking", "off"),
    ("userknownhostsfile", "/dev/null"),
    ("userknownhostsfile", "nul"),
    ("globalknownhostsfile", "/dev/null"),
)
TUNNEL_SAFE_SSH_OPTION_KEYS = frozenset({
    "port",
    "user",
    "identityfile",
    "identitiesonly",
    "proxyjump",
    "connecttimeout",
    "serveraliveinterval",
    "serveralivecountmax",
    "loglevel",
    "exitonforwardfailure",
    "batchmode",
    "tcpkeepalive",
    "compression",
    "ciphers",
    "macs",
    "kexalgorithms",
    "addressfamily",
    "bindaddress",
    "ipqos",
})
CANONICAL_HARNESSES = ("codex", "claude", "pi", "agy", "dsh", "opencode", "acp")
HARNESS_ALIASES = {"gemini": "agy"}
VALID_DRIVER_PERMISSION_MODES = frozenset({"default", "plan", "accept-edits", "workspace-write", "auto", "bypass"})
VALID_ACP_PERMISSION_POLICIES = frozenset({
    "deny",
    "allow-once",
    "allow-always",
    *VALID_DRIVER_PERMISSION_MODES,
})


class ConfigError(RuntimeError):
    """Unreadable or malformed persistent configuration file (maps to exit 1)."""


class ConfigUsageError(ValueError):
    """Invalid user-supplied configuration or state-dir value (maps to exit 2)."""


def _config_base() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))


def default_config_path(explicit: str | Path | None = None) -> Path:
    """Return the user-level config destination, outside any agent home."""
    raw = explicit if explicit is not None else env_get("HMUX_CONFIG_FILE")
    if raw is not None:
        if not str(raw).strip():
            source = "--config-file" if explicit is not None else "HMUX_CONFIG_FILE"
            raise ConfigUsageError(f"{source} must not be empty or whitespace")
        return Path(str(raw).strip()).expanduser().resolve()
    return (_config_base() / "hmux" / "config.json").expanduser().resolve()


def _default_state_dir(codex_home: Path, *, inspect_legacy: bool = True) -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "share"))
    primary_path = (base / "harness-mux").expanduser().absolute()
    if not inspect_legacy:
        return primary_path
    primary = primary_path.resolve()
    legacy = codex_home / HOME_STATE_NAME

    def has_data(path: Path) -> bool:
        try:
            return next(path.iterdir(), None) is not None
        except FileNotFoundError:
            return False

    if has_data(legacy):
        if primary != legacy.resolve() and has_data(primary):
            raise ConfigError(
                f"Both default state directories contain data: {legacy} and {primary}. "
                "Choose one with --state-dir or hmux config set --state-dir."
            )
        return legacy
    return primary


def validate_state_dir(raw: str | Path, *, source_name: str = "--state-dir") -> Path:
    """Validate and resolve a directory path without creating it."""
    text = str(raw).strip()
    if not text:
        raise ConfigUsageError(f"{source_name} must not be empty or whitespace")
    resolved = Path(text).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ConfigUsageError(f"{source_name} exists and is not a directory: {resolved}")
    return resolved


DOORBELL_MODES = ("auto", "dgram", "poll")
DEFAULT_PROVIDER_MODES = ("managed", "app-only")
_DEFAULT_PROVIDER_MODE_ALIASES = {"auto": "managed"}


def validate_doorbell_mode(mode: str) -> str:
    if mode not in DOORBELL_MODES:
        raise ConfigUsageError("doorbellMode must be auto, dgram, or poll")
    return mode


def validate_default_provider_mode(mode: str) -> str:
    if not isinstance(mode, str):
        raise ConfigUsageError("defaultProviderMode must be managed or app-only")
    normalized = _DEFAULT_PROVIDER_MODE_ALIASES.get(mode, mode)
    if normalized not in DEFAULT_PROVIDER_MODES:
        raise ConfigUsageError("defaultProviderMode must be managed or app-only")
    return normalized


def socket_directory(raw: str | Path) -> Path:
    if not str(raw).strip():
        raise ConfigUsageError("socketDir must not be empty or whitespace")
    # Keep the original path so the listener can reject symlinks.
    return Path(str(raw).strip()).expanduser().absolute()


def validate_identifier(raw: str, *, label: str, reserved: frozenset[str] = frozenset()) -> str:
    cleaned = (raw or "").strip()
    if not cleaned or not _IDENTIFIER_RE.match(cleaned) or ".." in cleaned:
        raise ConfigUsageError(
            f"Invalid {label}: use 1-64 characters matching [A-Za-z0-9._-], starting with alphanumeric and without '..'"
        )
    if cleaned.casefold() in reserved:
        raise ConfigUsageError(f"Invalid {label}: '{cleaned}' is reserved")
    return cleaned


def validate_node_name(raw: str) -> str:
    return validate_identifier(raw, label="node name", reserved=_RESERVED_NODE_NAMES)


def validate_bus_name(raw: str) -> str:
    return validate_identifier(raw, label="bus name")


def validate_node_id(raw: str) -> str:
    return validate_identifier(raw, label="nodeId", reserved=frozenset({"all"}))


def validate_ssh_target(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned) or cleaned.startswith("-"):
        raise ConfigUsageError("Invalid SSH target: must be a non-empty host or user@host not starting with '-'")
    return cleaned


def validate_ssh_options(options: list[str] | None) -> list[str]:
    if not options:
        return []
    if not isinstance(options, list):
        raise ConfigUsageError("sshOptions must be a list of Key=Value strings")
    cleaned: list[str] = []
    for item in options:
        if not isinstance(item, str) or not item.strip():
            raise ConfigUsageError("Each sshOption must be a non-empty string")
        opt = item.strip()
        if any(ord(ch) < 32 for ch in opt):
            raise ConfigUsageError("sshOption must not contain control characters")
        if "=" in opt:
            opt_key, opt_val = opt.split("=", 1)
        elif " " in opt:
            opt_key, opt_val = opt.split(None, 1)
        else:
            raise ConfigUsageError(f"Invalid sshOption '{opt}': expected Key=Value")
        k_low = opt_key.strip().casefold()
        v_low = opt_val.strip().strip("\"'").casefold()
        if k_low in _FORBIDDEN_SSH_OPTION_KEYS:
            raise ConfigUsageError(f"Forbidden SSH option for security: {opt_key.strip()}")
        for bad_k, bad_v in _FORBIDDEN_SSH_OPTION_PAIRS:
            if k_low == bad_k and v_low == bad_v:
                raise ConfigUsageError(f"Forbidden SSH option for security: {opt}")
        cleaned.append(f"{opt_key.strip()}={opt_val.strip()}")
    return cleaned


def validate_tunnel_ssh_options(options: list[str] | None, *, allow_unsafe: bool = False) -> list[str]:
    """Validate tunnel --ssh-option entries with a strict positive allowlist by default.

    When allow_unsafe=True, still blocks control characters and malformed entries while
    allowing advanced users to explicitly opt into custom OpenSSH options.
    """
    if not options:
        return []
    if not isinstance(options, list):
        raise ConfigUsageError("sshOptions must be a list of Key=Value strings")
    cleaned: list[str] = []
    for item in options:
        if not isinstance(item, str) or not item.strip():
            raise ConfigUsageError("Each sshOption must be a non-empty string")
        opt = item.strip()
        if any(ord(ch) < 32 for ch in opt):
            raise ConfigUsageError("sshOption must not contain control characters")
        if "=" in opt:
            opt_key, opt_val = opt.split("=", 1)
        elif " " in opt:
            opt_key, opt_val = opt.split(None, 1)
        else:
            raise ConfigUsageError(f"Invalid sshOption '{opt}': expected Key=Value")
        k_clean = opt_key.strip()
        v_clean = opt_val.strip()
        k_low = k_clean.casefold()
        if not allow_unsafe and k_low not in TUNNEL_SAFE_SSH_OPTION_KEYS:
            raise ConfigUsageError(
                f"SSH option '{k_clean}' is outside the safe tunnel allowlist. "
                f"Remediation: put custom host options in your ~/.ssh/config Host block, "
                f"or pass --unsafe-ssh-options to explicitly allow '{k_clean}'."
            )
        cleaned.append(f"{k_clean}={v_clean}")
    return cleaned


def normalize_harness_name(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        raise ConfigUsageError("--harness must not be empty")
    if cleaned == "all":
        return "all"
    canonical = HARNESS_ALIASES.get(cleaned, cleaned)
    if canonical not in CANONICAL_HARNESSES:
        raise ConfigUsageError(
            f"Unknown harness '{raw}'; expected one of: {', '.join(CANONICAL_HARNESSES)} (or alias 'gemini')"
        )
    return canonical


def validate_drivers_config(raw: object, *, source_name: str = "drivers config") -> dict[str, dict]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigUsageError(f"Invalid {source_name}: expected a JSON object")
    out: dict[str, dict] = {}
    for k, entry in raw.items():
        hname = normalize_harness_name(str(k))
        if not hname or hname == "all":
            raise ConfigUsageError(f"Invalid harness key in {source_name}: {k}")
        if not isinstance(entry, dict):
            raise ConfigUsageError(f"Invalid {source_name} for '{hname}': expected a JSON object")
        cleaned: dict = {}
        if "backend" in entry:
            if hname != "agy" or entry["backend"] not in ("cli", "app"):
                raise ConfigUsageError("Only drivers.agy.backend accepts cli or app")
            cleaned["backend"] = entry["backend"]
        if "appProject" in entry and entry["appProject"] is not None:
            if hname != "agy":
                raise ConfigUsageError("Only drivers.agy.appProject is supported")
            proj = str(entry["appProject"]).strip()
            if proj and any(ord(ch) < 32 for ch in proj):
                raise ConfigUsageError("drivers.agy.appProject must be a printable project name or UUID")
            if proj:
                cleaned["appProject"] = proj
        if entry.get("binary") is not None:
            b = str(entry["binary"]).strip()
            if not b or any(ord(ch) < 32 for ch in b):
                raise ConfigUsageError(f"drivers.{hname}.binary must be a non-empty printable path")
            cleaned["binary"] = b
        if entry.get("permissionMode") is not None:
            pm = str(entry["permissionMode"]).strip().lower()
            if pm not in VALID_DRIVER_PERMISSION_MODES:
                raise ConfigUsageError(
                    f"drivers.{hname}.permissionMode must be one of: {', '.join(sorted(VALID_DRIVER_PERMISSION_MODES))}"
                )
            cleaned["permissionMode"] = pm
        if entry.get("logRetentionDays") is not None:
            raw_days = entry["logRetentionDays"]
            if isinstance(raw_days, bool):
                raise ConfigUsageError(f"drivers.{hname}.logRetentionDays must be a finite nonnegative number")
            try:
                days = float(raw_days)
            except (TypeError, ValueError) as exc:
                raise ConfigUsageError(f"drivers.{hname}.logRetentionDays must be a finite nonnegative number") from exc
            if not math.isfinite(days) or days < 0:
                raise ConfigUsageError(f"drivers.{hname}.logRetentionDays must be finite and nonnegative")
            cleaned["logRetentionDays"] = days
        if hname == "acp":
            if entry.get("defaultAgent") is not None:
                cleaned["defaultAgent"] = validate_identifier(
                    str(entry["defaultAgent"]), label="drivers.acp.defaultAgent"
                )
            if entry.get("initTimeout") is not None:
                raw_to = entry["initTimeout"]
                if isinstance(raw_to, bool):
                    raise ConfigUsageError("drivers.acp.initTimeout must be a positive finite number")
                try:
                    init_to = float(raw_to)
                except (TypeError, ValueError) as exc:
                    raise ConfigUsageError("drivers.acp.initTimeout must be a positive finite number") from exc
                if not math.isfinite(init_to) or init_to <= 0:
                    raise ConfigUsageError("drivers.acp.initTimeout must be a positive finite number")
                cleaned["initTimeout"] = init_to
            if entry.get("profiles") is not None:
                raw_profiles = entry["profiles"]
                if not isinstance(raw_profiles, dict):
                    raise ConfigUsageError("drivers.acp.profiles must be a JSON object")
                cleaned_profiles: dict[str, dict] = {}
                for raw_pname, raw_pspec in raw_profiles.items():
                    pname = validate_identifier(str(raw_pname), label="drivers.acp.profiles key")
                    if not isinstance(raw_pspec, dict):
                        raise ConfigUsageError(f"drivers.acp.profiles.{pname} must be a JSON object")
                    pclean: dict = {}
                    if "legacySetModel" in raw_pspec:
                        if not isinstance(raw_pspec["legacySetModel"], bool):
                            raise ConfigUsageError("ACP legacySetModel must be boolean")
                        pclean["legacySetModel"] = raw_pspec["legacySetModel"]
                    if "mcpProfiles" in raw_pspec:
                        from .drivers.acp_mcp import validate_mcp_profiles
                        pclean["mcpProfiles"] = validate_mcp_profiles(raw_pspec["mcpProfiles"])
                    raw_cmd = raw_pspec.get("command")
                    if (
                        not isinstance(raw_cmd, list)
                        or not raw_cmd
                        or not all(isinstance(tok, str) and tok.strip() and not any(ord(c) < 32 for c in tok) for tok in raw_cmd)
                    ):
                        raise ConfigUsageError(
                            f"drivers.acp.profiles.{pname}.command must be a non-empty list of printable strings"
                        )
                    pclean["command"] = [tok.strip() for tok in raw_cmd]
                    if raw_pspec.get("permissionPolicy") is not None:
                        pp = str(raw_pspec["permissionPolicy"]).strip().lower()
                        if pp not in VALID_ACP_PERMISSION_POLICIES:
                            raise ConfigUsageError(
                                f"drivers.acp.profiles.{pname}.permissionPolicy must be one of: "
                                f"{', '.join(sorted(VALID_ACP_PERMISSION_POLICIES))}"
                            )
                        pclean["permissionPolicy"] = pp
                    if raw_pspec.get("initTimeout") is not None:
                        raw_pto = raw_pspec["initTimeout"]
                        if isinstance(raw_pto, bool):
                            raise ConfigUsageError(f"drivers.acp.profiles.{pname}.initTimeout must be a positive number")
                        try:
                            pto = float(raw_pto)
                        except (TypeError, ValueError) as exc:
                            raise ConfigUsageError(
                                f"drivers.acp.profiles.{pname}.initTimeout must be a positive number"
                            ) from exc
                        if not math.isfinite(pto) or pto <= 0:
                            raise ConfigUsageError(f"drivers.acp.profiles.{pname}.initTimeout must be positive")
                        pclean["initTimeout"] = pto
                    if raw_pspec.get("env") is not None:
                        raw_env = raw_pspec["env"]
                        if not isinstance(raw_env, dict) or not all(
                            isinstance(ek, str) and ek.strip() and isinstance(ev, str)
                            and not any(ord(c) < 32 for c in ek + ev)
                            for ek, ev in raw_env.items()
                        ):
                            raise ConfigUsageError(
                                f"drivers.acp.profiles.{pname}.env must be a string-to-string object"
                            )
                        pclean["env"] = {ek.strip(): ev for ek, ev in raw_env.items()}
                    cleaned_profiles[pname] = pclean
                cleaned["profiles"] = cleaned_profiles
        if cleaned:
            out[hname] = cleaned
    return out


def validate_tunnel_authorized_slots(raw: object, *, source_name: str = "tunnelAuthorizedSlots") -> dict[str, dict]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigUsageError(f"Invalid {source_name}: expected a JSON object")
    out: dict[str, dict] = {}
    for name, slot in raw.items():
        validate_node_name(str(name))
        if not isinstance(slot, dict):
            raise ConfigUsageError(f"Invalid {source_name} entry '{name}': expected a JSON object")
        entry: dict = {}
        if slot.get("remotePort") is not None:
            port = int(slot["remotePort"])
            if not (1024 <= port <= 65535):
                raise ConfigUsageError(f"{source_name}.{name}.remotePort must be between 1024 and 65535")
            entry["remotePort"] = port
        if slot.get("remoteUser") is not None:
            u = str(slot["remoteUser"]).strip()
            if not u or any(ch.isspace() or ord(ch) < 32 for ch in u):
                raise ConfigUsageError(f"{source_name}.{name}.remoteUser must be a valid username")
            entry["remoteUser"] = u
        if slot.get("bridgeSshAlias") is not None:
            entry["bridgeSshAlias"] = validate_ssh_target(str(slot["bridgeSshAlias"]))
        if slot.get("remoteOs") is not None:
            ros = str(slot["remoteOs"]).strip().lower()
            if ros not in _VALID_REMOTE_OS:
                raise ConfigUsageError(f"{source_name}.{name}.remoteOs must be auto, posix, or windows")
            entry["remoteOs"] = ros
        if slot.get("hostKeyAlias") is not None:
            entry["hostKeyAlias"] = validate_identifier(str(slot["hostKeyAlias"]), label="hostKeyAlias")
        if slot.get("knownHostsFile") is not None:
            kh = str(slot["knownHostsFile"]).strip()
            if not kh or any(ord(ch) < 32 for ch in kh):
                raise ConfigUsageError(f"{source_name}.{name}.knownHostsFile must be a printable path")
            entry["knownHostsFile"] = kh
        out[str(name)] = entry
    return out


def validate_node_spec(name: str, spec: dict, *, source_name: str = "node config") -> dict:
    validate_node_name(name)
    if not isinstance(spec, dict):
        raise ConfigError(f"Invalid {source_name} for '{name}': expected a JSON object")
    transport = str(spec.get("transport") or "ssh").strip().lower()
    if transport not in _VALID_TRANSPORTS:
        raise ConfigUsageError(f"Unsupported transport '{transport}' for node '{name}'; supported: ssh")
    target = validate_ssh_target(str(spec.get("target") or ""))
    remote_os = str(spec.get("remoteOs") or "auto").strip().lower()
    if remote_os not in _VALID_REMOTE_OS:
        raise ConfigUsageError(f"Invalid remoteOs '{remote_os}'; expected one of: auto, posix, windows")
    out: dict = {
        "transport": transport,
        "target": target,
        "remoteOs": remote_os,
    }
    from .nodes import get_remote_command

    remote_command = get_remote_command(name, spec)
    if remote_command is not None:
        if isinstance(remote_command, str):
            rc = remote_command.strip()
            if not rc or any(ord(ch) < 32 for ch in rc):
                raise ConfigUsageError("remoteCommand must be a non-empty printable command string")
            out["remoteCommand"] = rc
        elif isinstance(remote_command, list) and remote_command and all(isinstance(x, str) and x.strip() for x in remote_command):
            out["remoteCommand"] = [x.strip() for x in remote_command]
        else:
            raise ConfigUsageError("remoteCommand must be a non-empty string or list of strings")
    if spec.get("bus") is not None:
        out["bus"] = validate_bus_name(str(spec["bus"]))
    for opt_path_key in ("codexHome", "stateDir", "busDir", "configFile"):
        val = spec.get(opt_path_key)
        if val is not None:
            cleaned = str(val).strip()
            if not cleaned or any(ord(ch) < 32 for ch in cleaned):
                raise ConfigUsageError(f"{opt_path_key} must be a non-empty printable path")
            out[opt_path_key] = cleaned
    if spec.get("sshOptions") is not None:
        opts = validate_ssh_options(spec["sshOptions"])
        if opts:
            out["sshOptions"] = opts
    if "sshMultiplex" in spec and spec["sshMultiplex"] is not None:
        if not isinstance(spec["sshMultiplex"], bool):
            raise ConfigUsageError("sshMultiplex must be a boolean")
        out["sshMultiplex"] = spec["sshMultiplex"]
    return out


def _write_config_file(path: Path, data: dict) -> None:
    atomic_json(path, data)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def load_user_config(config_path: str | Path | None = None) -> tuple[Path, dict, bool]:
    """Load user config JSON. Returns (path, data, exists)."""
    check_config_env()
    path = default_config_path(config_path)
    data, source = _read_user_config(path, config_path=config_path, normalize_nodes=True)
    return path, data, source is not None


def _read_user_config(path: Path, *, config_path: str | Path | None, normalize_nodes: bool) -> tuple[dict, Path | None]:
    data, exists = _load_config_file(path, normalize_nodes=normalize_nodes)
    if exists:
        return data, path
    if config_path is None and "HMUX_CONFIG_FILE" not in os.environ:
        legacy = (_config_base() / "cpr" / "config.json").expanduser().resolve()
        if legacy.is_file():
            if os.name == "nt":
                command = f'mkdir "{path.parent}" & copy "{legacy}" "{path}"'
            else:
                command = f"mkdir -p {shlex.quote(str(path.parent))} && cp {shlex.quote(str(legacy))} {shlex.quote(str(path))}"
            raise ConfigUsageError(f"Legacy config found. Copy it manually: {command}")
    return {}, None


DOTTED_DEFAULTS = {
    "organization.enabled": False,
    "organization.codexSection": "Agent Tasks",
    "organization.nativeTitlePrefix": "",
    "attribution.messagePrefix": "none",
}
_PINNED_ID = "01984de2-8f74-7c91-a3b2-5c5e937cf318"


def _resolve_settings(data):
    from .attribution import validate_template

    settings = {"organization": {}, "attribution": {}}
    for path, default in DOTTED_DEFAULTS.items():
        group, field = path.split(".")
        section = data.get(group, {})
        if not isinstance(section, dict):
            raise ConfigUsageError(f"{group} must be a JSON object")
        value = section.get(field, default)
        if field == "enabled":
            if type(value) is not bool:
                raise ConfigUsageError(f"{path} must be a JSON boolean")
        elif field == "codexSection":
            if value is not None and value != "":
                if not isinstance(value, str) or not value.strip():
                    raise ConfigUsageError(f"{path} requires a section name or id:<UUID>")
                if value.startswith("id:") and not re.fullmatch(
                    r"id:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value, re.IGNORECASE
                ):
                    raise ConfigUsageError(f"Invalid UUID for {path}")
                if value.removeprefix("id:").lower() == _PINNED_ID:
                    raise ConfigUsageError(f"{path} cannot target Pinned")
        else:
            validate_template(value, title=field == "nativeTitlePrefix")
        settings[group][field] = value
    return settings


def edit_setting(path, value=None, *, unset=False, config_path=None):
    if path not in DOTTED_DEFAULTS:
        raise ConfigUsageError(f"Unsupported config key: {path}")
    group, field = path.split(".")
    if not unset:
        if value is None:
            raise ConfigUsageError("config set requires a value")
        if path == "organization.enabled":
            if value not in ("true", "false"):
                raise ConfigUsageError(f"{path} must be true or false")
            value = value == "true"
        elif path == "organization.codexSection" and value == "null":
            value = None
    with _edit_user_config(config_path) as (file, data):
        if unset:
            section = data.get(group, {})
            section.pop(field, None)
            if not section:
                data.pop(group, None)
        else:
            data.setdefault(group, {})[field] = value
        settings = _resolve_settings(data)
    return {"configFile": str(file), "updated": True, group: settings[group]}


def _load_config_file(path: Path, *, normalize_nodes: bool) -> tuple[dict, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, False
    except (ValueError, OSError) as error:
        raise ConfigError(f"Invalid Harness Mux config file {path}: {error}") from error
    if not isinstance(data, dict):
        raise ConfigError(f"Invalid Harness Mux config file {path}: expected a JSON object")
    _resolve_settings(data)
    for dir_key in ("stateDir", "busDir", "socketDir"):
        if dir_key in data and data[dir_key] is not None:
            if not isinstance(data[dir_key], str) or not data[dir_key].strip():
                raise ConfigError(f"Invalid Harness Mux config file {path}: {dir_key} must be a non-empty string")
    if data.get("doorbellMode") is not None and data["doorbellMode"] not in DOORBELL_MODES:
        raise ConfigError(f"Invalid Harness Mux config file {path}: doorbellMode must be auto, dgram, or poll")
    if "nodeId" in data and data["nodeId"] is not None:
        if not isinstance(data["nodeId"], str) or not data["nodeId"].strip():
            raise ConfigError(f"Invalid Harness Mux config file {path}: nodeId must be a non-empty string")
    if "bus" in data and data["bus"] is not None:
        if not isinstance(data["bus"], str) or not data["bus"].strip():
            raise ConfigError(f"Invalid Harness Mux config file {path}: bus must be a non-empty string")
    if "nodes" in data and data["nodes"] is not None:
        if not isinstance(data["nodes"], dict):
            raise ConfigError(f"Invalid Harness Mux config file {path}: nodes must be a JSON object")
        # Migration errors are actionable usage errors, even for persisted nodes.
        from .nodes import get_remote_command

        for name, spec in data["nodes"].items():
            if isinstance(spec, dict):
                get_remote_command(name, spec)
                spec.pop("remoteCpr", None)
        try:
            nodes = {
                name: validate_node_spec(name, spec, source_name=f"config file {path}")
                for name, spec in data["nodes"].items()
            }
        except ConfigUsageError as error:
            raise ConfigError(f"Invalid Harness Mux config file {path}: {error}") from error
        if normalize_nodes:
            data["nodes"] = nodes
    if "allowTunnelRegistration" in data and data["allowTunnelRegistration"] is not None:
        if not isinstance(data["allowTunnelRegistration"], bool):
            raise ConfigError(f"Invalid Harness Mux config file {path}: allowTunnelRegistration must be a boolean")
    if "tunnelAuthorizedSlots" in data and data["tunnelAuthorizedSlots"] is not None:
        try:
            slots = validate_tunnel_authorized_slots(data["tunnelAuthorizedSlots"], source_name=f"config file {path}")
        except ConfigUsageError as error:
            raise ConfigError(f"Invalid Harness Mux config file {path}: {error}") from error
        if normalize_nodes:
            data["tunnelAuthorizedSlots"] = slots
    if "drivers" in data and data["drivers"] is not None:
        try:
            drivers = validate_drivers_config(data["drivers"], source_name=f"config file {path}")
        except ConfigUsageError as error:
            raise ConfigError(f"Invalid Harness Mux config file {path}: {error}") from error
        if normalize_nodes:
            data["drivers"] = drivers
    return data, True


@contextmanager
def _edit_user_config(config_path: str | Path | None):
    check_config_env()
    path = default_config_path(config_path)
    with FileLock(path.with_name(path.name + ".lock")):
        # Preserve the original representation and unknown fields on unrelated edits.
        data, source = _read_user_config(path, config_path=config_path, normalize_nodes=False)
        yield path, data
        if source is not None or data:
            _write_config_file(path, data)


def save_state_dir(raw: str | Path, config_path: str | Path | None = None) -> dict:
    """Atomically persist stateDir into the neutral user config file."""
    target = validate_state_dir(raw, source_name="--state-dir")
    with _edit_user_config(config_path) as (path, data):
        data["stateDir"] = str(target)
    return {
        "configFile": str(path),
        "stateDir": str(target),
        "updated": True,
    }


def clear_state_dir(config_path: str | Path | None = None) -> dict:
    """Remove stateDir, retaining a primary config to mask legacy settings."""
    return clear_config_fields(state_dir=True, config_path=config_path)


def save_config_fields(
    *,
    state_dir: str | Path | None = None,
    bus_dir: str | Path | None = None,
    bus: str | None = None,
    node_id: str | None = None,
    socket_dir: str | Path | None = None,
    doorbell_mode: str | None = None,
    default_provider_mode: str | None = None,
    allow_tunnel_registration: bool | None = None,
    driver_updates: dict[str, dict] | None = None,
    config_path: str | Path | None = None,
) -> dict:
    """Atomically persist one or more top-level user config fields."""
    if all(
        value is None
        for value in (
            state_dir,
            bus_dir,
            bus,
            node_id,
            socket_dir,
            doorbell_mode,
            default_provider_mode,
            allow_tunnel_registration,
            driver_updates,
        )
    ):
        raise ConfigUsageError("Specify at least one config field to set")
    validated_drivers = validate_drivers_config(driver_updates) if driver_updates is not None else None
    with _edit_user_config(config_path) as (path, data):
        out: dict = {"configFile": str(path), "updated": True}
        if state_dir is not None:
            target = validate_state_dir(state_dir, source_name="--state-dir")
            data["stateDir"] = str(target)
            out["stateDir"] = str(target)
        if bus_dir is not None:
            target_bus = validate_state_dir(bus_dir, source_name="--bus-dir")
            data["busDir"] = str(target_bus)
            out["busDir"] = str(target_bus)
        if bus is not None:
            cleaned_bus = validate_bus_name(bus)
            data["bus"] = cleaned_bus
            out["bus"] = cleaned_bus
        if node_id is not None:
            cleaned_node = validate_node_id(node_id)
            data["nodeId"] = cleaned_node
            out["nodeId"] = cleaned_node
        if socket_dir is not None:
            out["socketDir"] = data["socketDir"] = str(socket_directory(socket_dir))
        if doorbell_mode is not None:
            out["doorbellMode"] = data["doorbellMode"] = validate_doorbell_mode(doorbell_mode)
        if default_provider_mode is not None:
            out["defaultProviderMode"] = data["defaultProviderMode"] = validate_default_provider_mode(
                default_provider_mode
            )
        if allow_tunnel_registration is not None:
            out["allowTunnelRegistration"] = data["allowTunnelRegistration"] = bool(allow_tunnel_registration)
        if validated_drivers is not None:
            existing = dict(data.get("drivers") or {})
            for hname, patch in validated_drivers.items():
                merged = {**(existing.get(hname) or {}), **patch}
                existing[hname] = merged
            data["drivers"] = existing
            out["drivers"] = existing
    return out


def clear_config_fields(
    *,
    state_dir: bool = False,
    bus_dir: bool = False,
    bus: bool = False,
    node_id: bool = False,
    socket_dir: bool = False,
    doorbell_mode: bool = False,
    default_provider_mode: bool = False,
    allow_tunnel_registration: bool = False,
    clear_driver: str | None = None,
    config_path: str | Path | None = None,
) -> dict:
    """Remove one or more top-level fields from user config."""
    if not any((
        state_dir,
        bus_dir,
        bus,
        node_id,
        socket_dir,
        doorbell_mode,
        default_provider_mode,
        allow_tunnel_registration,
        clear_driver is not None,
    )):
        raise ConfigUsageError("Specify at least one config field to unset")
    driver_key = normalize_harness_name(clear_driver) if clear_driver is not None else None
    if driver_key == "all":
        raise ConfigUsageError("Specify a single harness name to unset under drivers")
    with _edit_user_config(config_path) as (path, data):
        cleared_any = False
        out: dict = {"configFile": str(path)}
        for flag, key_name in (
            (state_dir, "stateDir"),
            (bus_dir, "busDir"),
            (bus, "bus"),
            (node_id, "nodeId"),
            (socket_dir, "socketDir"),
            (doorbell_mode, "doorbellMode"),
            (default_provider_mode, "defaultProviderMode"),
            (allow_tunnel_registration, "allowTunnelRegistration"),
        ):
            if flag:
                if key_name in data and data[key_name] is not None:
                    cleared_any = True
                data.pop(key_name, None)
                out[key_name] = None
        if driver_key is not None:
            drivers = dict(data.get("drivers") or {})
            if driver_key in drivers:
                drivers.pop(driver_key, None)
                cleared_any = True
            if drivers:
                data["drivers"] = drivers
            else:
                data.pop("drivers", None)
            out["clearedDriver"] = driver_key
    out["cleared"] = cleared_any
    return out


def save_node_config(name: str, spec: dict, config_path: str | Path | None = None) -> dict:
    validated = validate_node_spec(name, spec)
    with _edit_user_config(config_path) as (path, data):
        nodes = data.get("nodes") or {}
        existed = name in nodes
        nodes[name] = validated
        data["nodes"] = nodes
    return {
        "configFile": str(path),
        "node": name,
        "spec": validated,
        "updated": existed,
        "added": not existed,
    }


def remove_node_config(name: str, config_path: str | Path | None = None) -> dict:
    validate_node_name(name)
    with _edit_user_config(config_path) as (path, data):
        nodes = data.get("nodes") or {}
        removed = nodes.pop(name, None) is not None
        if not nodes:
            data.pop("nodes", None)
    return {
        "configFile": str(path),
        "node": name,
        "removed": removed,
    }


def default_local_node_id(configured: str | None = None) -> str:
    env_id = (env_get("HMUX_NODE_ID") or "").strip()
    if env_id:
        return validate_node_id(env_id)
    if configured:
        return configured
    try:
        raw_host = socket.gethostname().split(".")[0]
        cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", raw_host).strip(".-_")[:64]
        if cleaned and cleaned.casefold() != "all" and _IDENTIFIER_RE.match(cleaned):
            return cleaned
    except OSError:
        pass
    return "local"


def resolve_state_dir(
    *,
    home: str | Path | None = None,
    state_dir: str | Path | None = None,
    bus_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    inspect_config: bool = False,
    bus_only: bool = False,
) -> dict:
    """Resolve directories without writing, honoring CLI, environment, home and config."""
    codex_home = Path(home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().absolute()
    check_config_env()
    cfg_path = default_config_path(config_path)
    cfg_exists = cfg_path.exists()
    cfg_source: Path | None = None
    env_state = os.environ.get("HMUX_STATE_DIR")
    env_bus = os.environ.get("HMUX_BUS_DIR")
    configured_state: str | None = None
    configured_bus_dir: str | None = None
    configured_bus_path: Path | None = None
    configured_socket_dir: Path | None = None
    configured_doorbell_mode: str | None = None
    configured_default_provider_mode: str | None = None
    configured_bus: str | None = None
    configured_node_id: str | None = None
    configured_nodes: dict[str, dict] = {}
    configured_allow_tunnel_registration: bool = False
    configured_tunnel_slots: dict[str, dict] = {}
    configured_drivers: dict[str, dict] = {}
    settings = _resolve_settings({})
    cfg_loaded = False

    def _read_config_once() -> None:
        nonlocal cfg_source, configured_state, configured_bus_dir, configured_bus_path
        nonlocal configured_socket_dir, configured_doorbell_mode, configured_default_provider_mode
        nonlocal configured_bus, configured_node_id, configured_nodes, cfg_loaded
        nonlocal configured_allow_tunnel_registration, configured_tunnel_slots, configured_drivers
        if cfg_loaded:
            return
        cfg_loaded = True
        data, cfg_source = _read_user_config(cfg_path, config_path=config_path, normalize_nodes=True)
        settings.update(_resolve_settings(data))
        raw_cfg = data.get("stateDir")
        if raw_cfg is not None:
            if bus_only and (bus_dir is not None or env_bus is not None or
                             (home is None and state_dir is None and data.get("busDir"))):
                configured_state = str(Path(raw_cfg.strip()).expanduser().absolute())
            else:
                configured_state = str(validate_state_dir(raw_cfg, source_name=f"config stateDir ({cfg_source})"))
        raw_bus_dir = data.get("busDir")
        if raw_bus_dir is not None:
            configured_bus_path = Path(raw_bus_dir.strip()).expanduser().absolute()
            configured_bus_dir = str(validate_state_dir(raw_bus_dir, source_name=f"config busDir ({cfg_source})"))
        if data.get("socketDir") is not None:
            configured_socket_dir = socket_directory(data["socketDir"])
        configured_doorbell_mode = data.get("doorbellMode")
        configured_default_provider_mode = data.get("defaultProviderMode")
        raw_bus = data.get("bus")
        if raw_bus is not None:
            configured_bus = validate_bus_name(raw_bus)
        raw_node_id = data.get("nodeId")
        if raw_node_id is not None:
            configured_node_id = validate_node_id(raw_node_id)
        if isinstance(data.get("nodes"), dict):
            configured_nodes = data["nodes"]
        configured_allow_tunnel_registration = bool(data.get("allowTunnelRegistration", False))
        if isinstance(data.get("tunnelAuthorizedSlots"), dict):
            configured_tunnel_slots = data["tunnelAuthorizedSlots"]
        if isinstance(data.get("drivers"), dict):
            configured_drivers = data["drivers"]

    if inspect_config:
        _read_config_once()

    if bus_only:
        try:
            _read_config_once()
        except ConfigError:
            if all(value is None for value in (bus_dir, env_bus, state_dir, env_state, home)):
                raise
    use_config_bus = home is None and state_dir is None
    independent_bus = bus_dir is not None or env_bus is not None or (use_config_bus and configured_bus_dir is not None)
    if not bus_only or not (independent_bus or state_dir is not None or env_state is not None
                            or (home is None and configured_state is not None)):
        codex_home = codex_home.resolve()

    def state_path(raw, source_name):
        if bus_only and independent_bus:
            text = str(raw).strip()
            if not text:
                raise ConfigUsageError(f"{source_name} must not be empty or whitespace")
            return Path(text).expanduser().absolute()
        return validate_state_dir(raw, source_name=source_name)

    if state_dir is not None:
        effective = state_path(state_dir, "--state-dir")
        source = "cli"
        using_custom = True
        try:
            _read_config_once()
        except ConfigError:
            pass
    elif env_state is not None:
        effective = state_path(env_state, "HMUX_STATE_DIR")
        source = "env"
        using_custom = True
        try:
            _read_config_once()
        except ConfigError:
            pass
    elif home is not None:
        effective = codex_home / HOME_STATE_NAME
        source = "home"
        using_custom = False
    else:
        _read_config_once()
        if configured_state is not None:
            effective = Path(configured_state)
            source = "config"
            using_custom = True
        else:
            effective = _default_state_dir(codex_home, inspect_legacy=not (bus_only and independent_bus))
            source = "default"
            using_custom = False

    # Resolve busDir (falls back cleanly to effective stateDir on single-machine).
    if bus_dir is not None:
        effective_bus = validate_state_dir(bus_dir, source_name="--bus-dir")
        bus_path = Path(str(bus_dir).strip()).expanduser().absolute()
        bus_source = "cli"
    elif env_bus is not None:
        effective_bus = validate_state_dir(env_bus, source_name="HMUX_BUS_DIR")
        bus_path = Path(env_bus.strip()).expanduser().absolute()
        bus_source = "env"
    elif use_config_bus and configured_bus_dir is not None:
        effective_bus = Path(configured_bus_dir)
        bus_path = configured_bus_path
        bus_source = "config"
    else:
        effective_bus = effective
        bus_path = effective
        bus_source = "state"

    env_bus_name = os.environ.get("HMUX_BUS")
    if env_bus_name is not None:
        effective_bus_name: str | None = validate_bus_name(env_bus_name)
    else:
        effective_bus_name = configured_bus

    # Explicit shared bus declaration implies hybrid wake + cross-host POSIX locking.
    shared_bus = bool(effective_bus_name and bus_source in {"cli", "env", "config"})
    effective_node_id = default_local_node_id(configured_node_id)
    env_socket = os.environ.get("HMUX_SOCKET_DIR")

    if not bus_only and not cfg_loaded:
        # Ensure non-bus Codex commands (including --home / SSH codexHome) still read defaultProviderMode.
        try:
            _read_config_once()
        except ConfigError:
            pass

    effective_default_provider_mode = "managed"
    if not bus_only or inspect_config:
        env_dpm = os.environ.get("HMUX_DEFAULT_PROVIDER_MODE")
        if env_dpm is not None:
            effective_default_provider_mode = validate_default_provider_mode(env_dpm.strip())
        elif configured_default_provider_mode is not None:
            try:
                effective_default_provider_mode = validate_default_provider_mode(configured_default_provider_mode)
            except ConfigUsageError as error:
                raise ConfigError(f"Invalid Harness Mux config file {cfg_source or cfg_path}: {error}") from error

    return {
        "codexHome": codex_home,
        "configFile": cfg_path,
        "configExists": cfg_exists,
        "configSource": cfg_source,
        "configuredStateDir": configured_state,
        "effectiveStateDir": effective,
        "stateSource": source,
        "usingCustomState": using_custom,
        "configuredBusDir": configured_bus_dir,
        "effectiveBusDir": effective_bus,
        "busPath": bus_path,
        "busSource": bus_source,
        "configuredBus": configured_bus,
        "effectiveBus": effective_bus_name,
        "sharedBus": shared_bus,
        "configuredNodeId": configured_node_id,
        "effectiveNodeId": effective_node_id,
        "nodes": configured_nodes,
        "configuredSocketDir": configured_socket_dir,
        "effectiveSocketDir": socket_directory(env_socket) if env_socket is not None else configured_socket_dir,
        "doorbellMode": configured_doorbell_mode or "auto",
        "configuredDefaultProviderMode": configured_default_provider_mode,
        "defaultProviderMode": effective_default_provider_mode,
        "allowTunnelRegistration": configured_allow_tunnel_registration,
        "tunnelAuthorizedSlots": configured_tunnel_slots,
        "drivers": configured_drivers,
        **settings,
    }


def redact_drivers_config(drivers: dict | None) -> dict:
    """Hide ACP arguments, environment values and MCP definitions from CLI/RPC output."""
    if not isinstance(drivers, dict):
        return {}
    out: dict = {}
    for hname, hcfg in drivers.items():
        if not isinstance(hcfg, dict):
            out[hname] = hcfg
            continue
        cleaned = dict(hcfg)
        if str(hname).strip().lower() == "acp" and isinstance(cleaned.get("profiles"), dict):
            redacted_profiles: dict = {}
            for pname, pcfg in cleaned["profiles"].items():
                if isinstance(pcfg, dict):
                    pcopy = dict(pcfg)
                    pcopy.pop("mcpProfiles", None)
                    if isinstance(pcopy.get("command"), list):
                        pcopy["command"] = pcopy["command"][:1]
                    if isinstance(pcopy.get("env"), dict):
                        pcopy["env"] = {str(ek): "<redacted>" for ek in pcopy["env"]}
                    redacted_profiles[pname] = pcopy
                else:
                    redacted_profiles[pname] = pcfg
            cleaned["profiles"] = redacted_profiles
        out[hname] = cleaned
    return out


def format_config_text(result: dict) -> str:
    """Format `hmux config show` output for human reading."""
    lines = [
        f"configFile: {result['configFile']} ({'exists' if result.get('configExists') else 'not created'})",
        f"configSource: {result.get('configSource') or '(none)'}",
        f"configuredStateDir: {result.get('configuredStateDir') or '(unset)'}",
        f"effectiveStateDir: {result['effectiveStateDir']} (source: {result['stateSource']})",
    ]
    if result.get("configuredBusDir") or result.get("configuredBus") or result.get("busSource") != "state":
        lines.append(f"configuredBusDir: {result.get('configuredBusDir') or '(unset)'}")
        lines.append(
            f"effectiveBusDir: {result.get('effectiveBusDir', result['effectiveStateDir'])} "
            f"(source: {result.get('busSource', 'state')}, sharedBus: {bool(result.get('sharedBus'))})"
        )
        lines.append(f"bus: {result.get('effectiveBus') or '(local-only)'}")
    if result.get("configuredNodeId"):
        lines.append(f"nodeId: {result['configuredNodeId']}")
    if result.get("nodeCount"):
        lines.append(f"configuredNodes: {result['nodeCount']}")
    lines.append(f"socketDir: {result.get('effectiveSocketDir') or '(auto)'}")
    lines.append(f"doorbellMode: {result['doorbellMode']}")
    lines.append(f"defaultProviderMode: {result.get('defaultProviderMode', 'managed')}")
    if result.get("allowTunnelRegistration"):
        lines.append("allowTunnelRegistration: true")
    for path in DOTTED_DEFAULTS:
        group, field = path.split(".")
        if group in result:
            lines.append(f"{path}: {json.dumps(result[group][field], ensure_ascii=False)}")
    if result.get("drivers"):
        lines.append(f"drivers: {', '.join(sorted(result['drivers']))}")
    return "\n".join(lines)
