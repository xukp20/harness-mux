"""CLI integration for harness discovery and setup."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .base import skill_source, skill_status
from .registry import ADAPTERS
from .setup import format_text as format_setup_text, setup
from ..config import CANONICAL_HARNESSES, resolve_state_dir
from ..drivers import DriverRegistry


# Direct CLI drivers registered in CANONICAL_HARNESSES that do not ship a skill adapter.
_CLI_ONLY = tuple(h for h in CANONICAL_HARNESSES if h not in ADAPTERS and h != "acp")


def add_parsers(commands):
    group = commands.add_parser("harness", help="Inspect and configure host integrations")
    subcommands = group.add_subparsers(dest="harness_command", required=True)
    for name in ("list", "doctor", "setup"):
        command = subcommands.add_parser(name)
        command.add_argument("--format", choices=("json", "text"), default="json")
        if name == "doctor":
            command.add_argument("harness_name", choices=(*ADAPTERS, *_CLI_ONLY), nargs="?")
        if name == "setup":
            command.add_argument("harness_name", choices=ADAPTERS)
            command.add_argument("--home", dest="harness_home", type=Path)
            command.add_argument("--apply", action="store_true", help="Apply a confirmed plan")
            command.add_argument("--yes", action="store_true", help="Confirm an applied plan in scripts")
            command.add_argument("--revert", action="store_true", help="Plan restoration of the latest backup")
            command.add_argument("--with-async-ext", action="store_true", help="Include the pinned Pi extension")


def run(args) -> dict:
    resolved = resolve_state_dir(home=args.home, state_dir=args.state_dir, bus_dir=args.bus_dir,
                                 config_path=args.config_file, bus_only=True)
    bus = resolved["effectiveBusDir"]
    name = getattr(args, "harness_name", None)
    if args.harness_command == "setup":
        adapter = ADAPTERS[name]
        home = args.harness_home.expanduser().absolute() if args.harness_home else adapter.home()
        return setup(adapter, home, bus, apply=args.apply, yes=args.yes,
                     revert=args.revert, with_async=args.with_async_ext)

    result = {"harnesses": []}
    detailed = args.harness_command == "doctor"
    if detailed:
        path = resolved["busPath"]
        exists = path.is_dir()
        physical = path.resolve() == path.absolute()
        result["bus"] = {"path": str(path), "effectivePath": str(bus), "exists": exists,
                         "physical": physical, "writable": exists and physical and os.access(path, os.W_OK | os.X_OK)}
        drv_registry = DriverRegistry(
            resolved["effectiveStateDir"],
            drivers_config=resolved.get("drivers"),
            home=args.home,
            binary=getattr(args, "binary", None),
            app_socket=getattr(args, "app_socket", None),
            bus_dir=str(bus),
            config_path=args.config_file,
        )
        if name in _CLI_ONLY:
            result["drivers"] = {name: drv_registry.get(name).probe(include_version=False)}
            return result
        result["drivers"] = drv_registry.probe_all(include_version=False)
    for adapter in (ADAPTERS[name],) if name is not None else ADAPTERS.values():
        home = adapter.home()
        row = {"name": adapter.name, "binary": adapter.probe_binary(), "home": str(home),
               "homeExists": home.is_dir(), "skills": skill_status(adapter, home, skill_source(home))}
        if detailed and adapter.diagnostics:
            row.update(adapter.diagnostics(home, bus))
        if detailed and "drivers" in result:
            driver_key = "agy" if adapter.name == "gemini" else adapter.name
            if driver_key in result["drivers"]:
                row["layer1Driver"] = result["drivers"][driver_key]
        result["harnesses"].append(row)
    return result


def format_text(result: dict) -> str:
    if "harnesses" not in result:
        return format_setup_text(result)
    lines = []
    if "bus" in result:
        bus = result["bus"]
        lines.append(f"Bus {bus['path']}  exists={bus['exists']} physical={bus['physical']} writable={bus['writable']}")
    for row in result["harnesses"]:
        binary = row["binary"]
        lines.append(f"{row['name']}  {binary['path'] or '(binary missing)'}  {binary['version'] or '(version unavailable)'}")
        lines.append(f"  Home {row['home']}" + ("" if row["homeExists"] else " (missing)"))
        for skill in row["skills"]:
            if skill["expected"] or skill["status"] != "missing":
                lines.append(f"  {skill['status']}  {skill['path']}")
        for name in ("asyncExtensions", "recommendedAsyncExtension", "activeProfile", "profiles", "headlessCommand"):
            if name in row:
                lines.append(f"  {name}  {json.dumps(row[name], ensure_ascii=False)}")
        if "layer1Driver" in row:
            drv = row["layer1Driver"]
            caps = drv.get("capabilities") or {}
            lines.append(
                f"  layer1Driver  harness={drv.get('harness')} installed={drv.get('installed')} "
                f"binary={drv.get('binary') or '(missing)'} transport={caps.get('transport')} "
                f"fork={caps.get('supportsFork')} multiProvider={caps.get('supportsMultiProvider')}"
            )
    for key in _CLI_ONLY:
        drv = result.get("drivers", {}).get(key)
        if drv:
            lines.append(f"{key}  installed={bool(drv.get('installed'))}  "
                         f"binary={drv.get('binary') or '(missing)'}  transport=detached-cli")
    acp_drv = (result.get("drivers") or {}).get("acp")
    if isinstance(acp_drv, dict):
        installed_profs = acp_drv.get("installedProfiles") or []
        lines.append(
            f"acp  installed={bool(acp_drv.get('installed'))}  "
            f"profiles={','.join(installed_profs) if installed_profs else '(none)'}"
        )
        for prof in acp_drv.get("profiles") or []:
            if isinstance(prof, dict):
                status = prof.get("binary") or "(missing)"
                lines.append(
                    f"  {prof.get('name')}  {status}  source={prof.get('source')} policy={prof.get('permissionPolicy')}"
                )
    return "\n".join(lines)
