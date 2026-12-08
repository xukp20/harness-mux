"""Multi-node registry, object ownership resolver (Node vs Bus), and inventory formatting."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .compat import get_remote_command
from .config import (
    CANONICAL_HARNESSES,
    ConfigUsageError,
    HARNESS_ALIASES,
    resolve_state_dir,
    validate_node_name,
)
from .state import read_json


@dataclass(frozen=True)
class NodeSpec:
    name: str
    transport: str = "ssh"
    target: str = ""
    remote_command: str | list[str] | None = None
    remote_os: str = "auto"
    bus: str | None = None
    codex_home: str | None = None
    state_dir: str | None = None
    bus_dir: str | None = None
    config_file: str | None = None
    ssh_options: tuple[str, ...] = field(default_factory=tuple)
    ssh_config_file: str | None = None
    ssh_multiplex: bool | None = None
    ephemeral_tunnel: bool = False
    tunnel_port: int | None = None
    source: str = "config"

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any], *, source: str = "config") -> "NodeSpec":
        return cls(
            name=name,
            transport=str(raw.get("transport") or "ssh"),
            target=str(raw.get("target") or ""),
            remote_command=get_remote_command(raw),
            remote_os=str(raw.get("remoteOs") or "auto"),
            bus=raw.get("bus"),
            codex_home=raw.get("codexHome"),
            state_dir=raw.get("stateDir"),
            bus_dir=raw.get("busDir"),
            config_file=raw.get("configFile"),
            ssh_options=tuple(raw.get("sshOptions") or ()),
            ssh_config_file=raw.get("sshConfigFile"),
            ssh_multiplex=raw.get("sshMultiplex"),
            ephemeral_tunnel=bool(raw.get("ephemeralTunnel", False)),
            tunnel_port=int(raw["tunnelPort"]) if raw.get("tunnelPort") is not None else None,
            source=str(raw.get("source") or source),
        )

    def to_public_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "transport": self.transport,
            "target": self.target,
            "remoteOs": self.remote_os,
        }
        if self.remote_command is not None:
            out["remoteCommand"] = self.remote_command
        if self.bus is not None:
            out["bus"] = self.bus
        if self.codex_home is not None:
            out["codexHome"] = self.codex_home
        if self.state_dir is not None:
            out["stateDir"] = self.state_dir
        if self.bus_dir is not None:
            out["busDir"] = self.bus_dir
        if self.config_file is not None:
            out["configFile"] = self.config_file
        if self.ssh_options:
            out["sshOptions"] = list(self.ssh_options)
        if self.ssh_multiplex is not None:
            out["sshMultiplex"] = self.ssh_multiplex
        if self.ephemeral_tunnel:
            out["ephemeralTunnel"] = True
            if self.tunnel_port is not None:
                out["tunnelPort"] = self.tunnel_port
            out["source"] = self.source
        return out


class NodeRegistry:
    """Resolves Layer 1 node targets and Layer 2 bus ownership from user config."""

    def __init__(
        self,
        *,
        local_node_id: str,
        local_bus: str | None,
        shared_bus: bool,
        nodes: dict[str, NodeSpec],
    ):
        self.local_node_id = local_node_id
        self.local_bus = local_bus
        self.shared_bus = bool(shared_bus)
        self.nodes = dict(nodes)

    @classmethod
    def load(
        cls,
        *,
        home: str | Path | None = None,
        state_dir: str | Path | None = None,
        bus_dir: str | Path | None = None,
        config_path: str | Path | None = None,
        bus_only: bool = False,
    ) -> "NodeRegistry":
        resolved = resolve_state_dir(
            home=home,
            state_dir=state_dir,
            bus_dir=bus_dir,
            config_path=config_path,
            inspect_config=True,
            bus_only=bus_only,
        )
        specs = {
            name: NodeSpec.from_dict(name, raw, source="config")
            for name, raw in (resolved.get("nodes") or {}).items()
        }
        # Merge independent ephemeral tunnel registry read-only; never override hand-configured nodes.
        state_root = resolved.get("effectiveStateDir")
        if state_root is not None:
            reg_path = Path(state_root) / "tunnels" / "registered-nodes.json"
            reg_data = read_json(reg_path)
            if isinstance(reg_data, dict) and isinstance(reg_data.get("nodes"), dict):
                for name, raw in reg_data["nodes"].items():
                    if name not in specs and isinstance(raw, dict):
                        specs[name] = NodeSpec.from_dict(
                            name,
                            {**raw, "ephemeralTunnel": True},
                            source="tunnel-registry",
                        )
        return cls(
            local_node_id=resolved["effectiveNodeId"],
            local_bus=resolved.get("effectiveBus"),
            shared_bus=bool(resolved.get("sharedBus")),
            nodes=specs,
        )

    def list_nodes(self) -> list[NodeSpec]:
        return [self.nodes[k] for k in sorted(self.nodes)]

    def is_local_name(self, name: str | None) -> bool:
        if name is None:
            return True
        cleaned = name.strip()
        return cleaned == "" or cleaned == "local" or cleaned == self.local_node_id

    def get(self, name: str) -> NodeSpec:
        validate_node_name(name)
        spec = self.nodes.get(name)
        if spec is None:
            known = ", ".join(sorted(self.nodes)) or "(none)"
            raise ConfigUsageError(f"Unknown node '{name}'; configured nodes: {known}")
        return spec

    def resolve_layer1(self, node_arg: str | None) -> NodeSpec | None:
        """Return None for local execution, or NodeSpec for remote Layer 1 execution."""
        if self.is_local_name(node_arg):
            return None
        return self.get(str(node_arg).strip())

    def is_same_bus(self, spec: NodeSpec) -> bool:
        """True when a remote node explicitly shares the same Layer 2 bus as this host."""
        return bool(self.shared_bus and self.local_bus and spec.bus and spec.bus == self.local_bus)

    def resolve_layer2(self, node_arg: str | None) -> NodeSpec | None:
        """Return None when Layer 2 should use local/shared busDir directly, else remote NodeSpec."""
        if self.is_local_name(node_arg):
            return None
        spec = self.get(str(node_arg).strip())
        if self.is_same_bus(spec):
            return None
        return spec

    def parse_qualified_ref(self, raw: str, default_node: str | None = None) -> tuple[str | None, str]:
        """Parse optional `<node>:<ref>` prefix ONLY if `<node>` is 'local', local_node_id, or a configured node.

        This avoids misinterpreting colons in channel names, Windows paths (C:\\...), or thread IDs.
        Returns (remote_node_name_or_None_for_local, bare_ref).
        """
        if ":" in raw:
            prefix, rest = raw.split(":", 1)
            if rest and (prefix == "local" or prefix == self.local_node_id or prefix in self.nodes):
                return (None if self.is_local_name(prefix) else prefix), rest
        if default_node and not self.is_local_name(default_node):
            self.get(default_node)
            return default_node, raw
        return None, raw

    def parse_qualified_target(
        self,
        raw: str,
        *,
        default_node: str | None = None,
        default_harness: str | None = None,
    ) -> tuple[str | None, str | None, str]:
        """Parse `<id>`, `<harness>:<id>`, `<node>:<id>`, or `<node>:<harness>:<id>`.

        Disambiguation priority: configured node (or local/local_node_id) ALWAYS takes
        precedence over harness prefixes so existing node names never break.
        """
        known_harnesses = set(CANONICAL_HARNESSES) | set(HARNESS_ALIASES)
        node, rest = self.parse_qualified_ref(raw, default_node=default_node)
        harness = default_harness
        if ":" in rest:
            h_prefix, bare = rest.split(":", 1)
            h_low = h_prefix.strip().lower()
            if bare and h_low in known_harnesses:
                harness = HARNESS_ALIASES.get(h_low, h_low)
                rest = bare
        return node, harness, rest

    def qualify_sender(self, actor: str | None) -> str | None:
        if not actor:
            return actor
        if "@" in actor:
            return actor
        return f"{actor}@{self.local_node_id}"


def format_node_list_text(data: dict[str, Any]) -> str:
    lines = [
        f"Local Node: {data['localNodeId']} | bus={data.get('localBus') or '(local-only)'} | sharedBus={bool(data.get('sharedBus'))}",
    ]
    nodes = data.get("nodes") or []
    if not nodes:
        lines.append("(no remote nodes configured; add one with `hmux node add <name> --ssh <target>`)")
        return "\n".join(lines)
    for item in nodes:
        bus_part = f" | bus={item['bus']}" if item.get("bus") else ""
        route = "shared-bus(L2)+ssh(L1)" if item.get("sameBusAsLocal") else "ssh(L1+L2)"
        lines.append(
            f"- {item['name']} -> {item['transport']}://{item['target']} "
            f"(os={item.get('remoteOs', 'auto')}{bus_part}, route={route})"
        )
    return "\n".join(lines)


def format_inventory_text(data: dict[str, Any]) -> str:
    nodes = data.get("nodes") or []
    lines = [f"CPR Inventory ({len(nodes)} node(s))"]
    for item in nodes:
        node_name = item.get("node", "?")
        if not item.get("ok", True):
            lines.append(f"\n[{node_name}] ERROR: {item.get('error', 'unreachable')}")
            continue
        bus_label = item.get("bus") or "(local)"
        lines.append(f"\n[{node_name}] bus={bus_label} | os={item.get('os', '?')} | version={item.get('version', '?')}")
        servers = item.get("servers") or []
        if servers:
            srv_summary = ", ".join(
                f"{s.get('provider')}({'up' if s.get('reachable') else 'down'},{s.get('kind', '?')})"
                for s in servers
            )
            lines.append(f"  Codex Providers: {srv_summary}")
        threads = item.get("threads") or []
        lines.append(f"  Codex Threads: {len(threads)}")
        for th in threads[:10]:
            title = th.get("name") or "(untitled)"
            lines.append(f"    - {th.get('id')} [{th.get('modelProvider', '?')}] {title}")
        if len(threads) > 10:
            lines.append(f"    ... (+{len(threads) - 10} more)")
        harnesses_raw = item.get("harnesses") or []
        harnesses = list(harnesses_raw.values()) if isinstance(harnesses_raw, dict) else list(harnesses_raw)
        if harnesses:
            h_summary = ", ".join(
                f"{h.get('harness')}({'ok' if h.get('installed') else 'missing'}"
                f"{',L1' if (h.get('layer1Supported') or bool(h.get('capabilities'))) else ''})"
                for h in harnesses
                if isinstance(h, dict)
            )
            lines.append(f"  Harnesses: {h_summary}")
        driver_sessions = item.get("driverSessions") or []
        if driver_sessions:
            lines.append(f"  Driver Sessions: {len(driver_sessions)}")
            for sess in driver_sessions[:10]:
                title = sess.get("title") or "(untitled)"
                lines.append(
                    f"    - {sess.get('sessionId')} [{sess.get('harness', '?')}:{sess.get('status', '?')}] {title}"
                )
            if len(driver_sessions) > 10:
                lines.append(f"    ... (+{len(driver_sessions) - 10} more)")
        presence = item.get("presence") or []
        active_presence = [p for p in presence if p.get("status") != "stale"]
        lines.append(f"  Agent Presence: {len(active_presence)} active / {len(presence)} total")
        for p in active_presence[:10]:
            chs = ",".join(p.get("channels") or []) or "-"
            lines.append(
                f"    - {p.get('agent') or '?'} ({p.get('harness', '?')}, {p.get('status')}) "
                f"instance={p.get('instanceId')} channels={chs}"
            )
        channels = item.get("inboxChannels") or []
        scopes = item.get("mailScopes") or []
        lines.append(f"  Inbox Channels: {', '.join(channels) if channels else '(none)'}")
        lines.append(f"  Mail Scopes: {', '.join(scopes) if scopes else '(none)'}")
    return "\n".join(lines)
