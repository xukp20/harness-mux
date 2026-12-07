"""Persistent user-level configuration for CPR state/bus resolution and multi-node registry."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import socket

from .state import FileLock, atomic_json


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


class ConfigError(RuntimeError):
    """Unreadable or malformed persistent configuration file (maps to exit 1)."""


class ConfigUsageError(ValueError):
    """Invalid user-supplied configuration or state-dir value (maps to exit 2)."""


def default_config_path(explicit: str | Path | None = None) -> Path:
    """Return the neutral user-level config file path (outside any agent home)."""
    if explicit is not None:
        raw = str(explicit).strip()
        if not raw:
            raise ConfigUsageError("--config-file must not be empty or whitespace")
        return Path(raw).expanduser().resolve()
    env_path = os.environ.get("CPR_CONFIG_FILE")
    if env_path is not None:
        if not env_path.strip():
            raise ConfigUsageError("CPR_CONFIG_FILE must not be empty or whitespace")
        return Path(env_path).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return (base / "cpr" / "config.json").expanduser().resolve()


def validate_state_dir(raw: str | Path, *, source_name: str = "--state-dir") -> Path:
    """Validate and resolve a directory path without creating it."""
    text = str(raw).strip()
    if not text:
        raise ConfigUsageError(f"{source_name} must not be empty or whitespace")
    resolved = Path(text).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ConfigUsageError(f"{source_name} exists and is not a directory: {resolved}")
    return resolved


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
    remote_cpr = spec.get("remoteCpr")
    if remote_cpr is not None:
        if isinstance(remote_cpr, str):
            rc = remote_cpr.strip()
            if not rc or any(ord(ch) < 32 for ch in rc):
                raise ConfigUsageError("remoteCpr must be a non-empty printable command string")
            out["remoteCpr"] = rc
        elif isinstance(remote_cpr, list) and remote_cpr and all(isinstance(x, str) and x.strip() for x in remote_cpr):
            out["remoteCpr"] = [x.strip() for x in remote_cpr]
        else:
            raise ConfigUsageError("remoteCpr must be a non-empty string or list of strings")
    if spec.get("bus") is not None:
        out["bus"] = validate_bus_name(str(spec["bus"]))
    for opt_path_key in ("codexHome", "stateDir", "busDir"):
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
    if data:
        atomic_json(path, data)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    else:
        path.unlink(missing_ok=True)


def load_user_config(config_path: str | Path | None = None) -> tuple[Path, dict, bool]:
    """Load user config JSON. Returns (path, data, exists)."""
    path = default_config_path(config_path)
    data, exists = _load_config_file(path, normalize_nodes=True)
    return path, data, exists


def _load_config_file(path: Path, *, normalize_nodes: bool) -> tuple[dict, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, False
    except (ValueError, OSError) as error:
        raise ConfigError(f"Invalid CPR config file {path}: {error}") from error
    if not isinstance(data, dict):
        raise ConfigError(f"Invalid CPR config file {path}: expected a JSON object")
    for dir_key in ("stateDir", "busDir"):
        if dir_key in data and data[dir_key] is not None:
            if not isinstance(data[dir_key], str) or not data[dir_key].strip():
                raise ConfigError(f"Invalid CPR config file {path}: {dir_key} must be a non-empty string")
    if "nodeId" in data and data["nodeId"] is not None:
        if not isinstance(data["nodeId"], str) or not data["nodeId"].strip():
            raise ConfigError(f"Invalid CPR config file {path}: nodeId must be a non-empty string")
    if "bus" in data and data["bus"] is not None:
        if not isinstance(data["bus"], str) or not data["bus"].strip():
            raise ConfigError(f"Invalid CPR config file {path}: bus must be a non-empty string")
    if "nodes" in data and data["nodes"] is not None:
        if not isinstance(data["nodes"], dict):
            raise ConfigError(f"Invalid CPR config file {path}: nodes must be a JSON object")
        try:
            nodes = {
                name: validate_node_spec(name, spec, source_name=f"config file {path}")
                for name, spec in data["nodes"].items()
            }
        except ConfigUsageError as error:
            raise ConfigError(f"Invalid CPR config file {path}: {error}") from error
        if normalize_nodes:
            data["nodes"] = nodes
    return data, True


@contextmanager
def _edit_user_config(config_path: str | Path | None):
    path = default_config_path(config_path)
    with FileLock(path.with_name(path.name + ".lock")):
        # Preserve the original representation and unknown fields on unrelated edits.
        data, exists = _load_config_file(path, normalize_nodes=False)
        yield path, data
        if exists or data:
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
    """Remove stateDir from user config (deleting the file if it becomes empty)."""
    with _edit_user_config(config_path) as (path, data):
        had_key = data.pop("stateDir", None) is not None
    return {
        "configFile": str(path),
        "stateDir": None,
        "cleared": had_key,
    }


def save_config_fields(
    *,
    state_dir: str | Path | None = None,
    bus_dir: str | Path | None = None,
    bus: str | None = None,
    node_id: str | None = None,
    config_path: str | Path | None = None,
) -> dict:
    """Atomically persist one or more top-level user config fields."""
    if state_dir is None and bus_dir is None and bus is None and node_id is None:
        raise ConfigUsageError("Specify at least one of --state-dir, --bus-dir, --bus, or --node-id")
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
    return out


def clear_config_fields(
    *,
    state_dir: bool = False,
    bus_dir: bool = False,
    bus: bool = False,
    node_id: bool = False,
    config_path: str | Path | None = None,
) -> dict:
    """Remove one or more top-level fields from user config."""
    if not (state_dir or bus_dir or bus or node_id):
        raise ConfigUsageError("Specify at least one of --state-dir, --bus-dir, --bus, or --node-id")
    with _edit_user_config(config_path) as (path, data):
        cleared_any = False
        out: dict = {"configFile": str(path)}
        for flag, key_name in (
            (state_dir, "stateDir"),
            (bus_dir, "busDir"),
            (bus, "bus"),
            (node_id, "nodeId"),
        ):
            if flag:
                if key_name in data and data[key_name] is not None:
                    cleared_any = True
                data.pop(key_name, None)
                out[key_name] = None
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


def default_local_node_id() -> str:
    env_id = (os.environ.get("CPR_NODE_ID") or "").strip()
    if env_id:
        return validate_node_id(env_id)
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
) -> dict:
    """Resolve effective state and bus directories without creating directories.

    State directory precedence:
      1. CLI --state-dir
      2. Env CPR_STATE_DIR
      3. Explicit --home (<home>/provider-runtime)
      4. Persistent user config (stateDir in config.json)
      5. Default ($CODEX_HOME/provider-runtime or ~/.codex/provider-runtime)

    Bus directory precedence (Layer 2 mail/inbox/presence/cursors):
      1. CLI --bus-dir
      2. Env CPR_BUS_DIR
      3. Persistent user config (busDir in config.json) — unless explicit --home or --state-dir isolates a local test
      4. Effective stateDir (single-machine default: busDir == stateDir)
    """
    codex_home = Path(home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().resolve()
    cfg_path = default_config_path(config_path)
    cfg_exists = cfg_path.exists()
    configured_state: str | None = None
    configured_bus_dir: str | None = None
    configured_bus: str | None = None
    configured_node_id: str | None = None
    configured_nodes: dict[str, dict] = {}
    cfg_loaded = False

    def _read_config_once() -> None:
        nonlocal cfg_exists, configured_state, configured_bus_dir, configured_bus, configured_node_id, configured_nodes, cfg_loaded
        if cfg_loaded:
            return
        cfg_loaded = True
        _, data, cfg_exists = load_user_config(cfg_path)
        raw_cfg = data.get("stateDir")
        if raw_cfg is not None:
            configured_state = str(validate_state_dir(raw_cfg, source_name=f"config stateDir ({cfg_path})"))
        raw_bus_dir = data.get("busDir")
        if raw_bus_dir is not None:
            configured_bus_dir = str(validate_state_dir(raw_bus_dir, source_name=f"config busDir ({cfg_path})"))
        raw_bus = data.get("bus")
        if raw_bus is not None:
            configured_bus = validate_bus_name(raw_bus)
        raw_node_id = data.get("nodeId")
        if raw_node_id is not None:
            configured_node_id = validate_node_id(raw_node_id)
        if isinstance(data.get("nodes"), dict):
            configured_nodes = data["nodes"]

    if inspect_config:
        _read_config_once()

    if state_dir is not None:
        effective = validate_state_dir(state_dir, source_name="--state-dir")
        source = "cli"
        using_custom = True
        try:
            _read_config_once()
        except ConfigError:
            pass
    elif os.environ.get("CPR_STATE_DIR") is not None:
        effective = validate_state_dir(os.environ["CPR_STATE_DIR"], source_name="CPR_STATE_DIR")
        source = "env"
        using_custom = True
        try:
            _read_config_once()
        except ConfigError:
            pass
    elif home is not None:
        effective = codex_home / "provider-runtime"
        source = "home"
        using_custom = False
    else:
        _read_config_once()
        if configured_state is not None:
            effective = Path(configured_state)
            source = "config"
            using_custom = True
        else:
            effective = codex_home / "provider-runtime"
            source = "default"
            using_custom = False

    # Resolve busDir (falls back cleanly to effective stateDir on single-machine).
    if bus_dir is not None:
        effective_bus = validate_state_dir(bus_dir, source_name="--bus-dir")
        bus_source = "cli"
    elif os.environ.get("CPR_BUS_DIR") is not None:
        effective_bus = validate_state_dir(os.environ["CPR_BUS_DIR"], source_name="CPR_BUS_DIR")
        bus_source = "env"
    elif home is None and state_dir is None and configured_bus_dir is not None:
        effective_bus = Path(configured_bus_dir)
        bus_source = "config"
    else:
        effective_bus = effective
        bus_source = "state"

    env_bus_name = os.environ.get("CPR_BUS")
    if env_bus_name is not None:
        effective_bus_name: str | None = validate_bus_name(env_bus_name)
    else:
        effective_bus_name = configured_bus

    # Explicit shared bus declaration implies hybrid wake + cross-host POSIX locking.
    shared_bus = bool(effective_bus_name and bus_source in {"cli", "env", "config"})
    effective_node_id = configured_node_id or default_local_node_id()

    return {
        "codexHome": codex_home,
        "configFile": cfg_path,
        "configExists": cfg_exists,
        "configuredStateDir": configured_state,
        "effectiveStateDir": effective,
        "stateSource": source,
        "usingCustomState": using_custom,
        "configuredBusDir": configured_bus_dir,
        "effectiveBusDir": effective_bus,
        "busSource": bus_source,
        "configuredBus": configured_bus,
        "effectiveBus": effective_bus_name,
        "sharedBus": shared_bus,
        "configuredNodeId": configured_node_id,
        "effectiveNodeId": effective_node_id,
        "nodes": configured_nodes,
    }


def format_config_text(result: dict) -> str:
    """Format `cpr config show` output for human reading."""
    lines = [
        f"configFile: {result['configFile']} ({'exists' if result.get('configExists') else 'not created'})",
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
    return "\n".join(lines)
