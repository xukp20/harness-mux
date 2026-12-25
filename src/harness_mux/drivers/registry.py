"""Canonical Layer 1 SessionDriver registry and isolated multi-harness probing."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import CANONICAL_HARNESSES, ConfigUsageError, normalize_harness_name
from .acp import AcpDriver
from .agy import AgyDriver
from .base import SessionDriver
from .claude import ClaudeDriver
from .codex import CodexDriver
from .dsh import DshDriver
from .opencode import OpenCodeDriver
from .pi import PiDriver
from .store import SessionOverlayStore, validate_filters

_DETACHED_DRIVER_CLASSES = {
    "claude": ClaudeDriver,
    "pi": PiDriver,
    "agy": AgyDriver,
    "dsh": DshDriver,
    "opencode": OpenCodeDriver,
    "acp": AcpDriver,
}


def parse_harness_frame(harness: str, raw_line: str) -> dict[str, Any] | None:
    canonical = normalize_harness_name(harness)
    cls = _DETACHED_DRIVER_CLASSES.get(canonical)
    if cls is None:
        return None
    return cls.parse_frame(raw_line)


class DriverRegistry:
    """Equal registry of all Layer 1 SessionDrivers (`codex`, `claude`, `pi`, `agy`, `dsh`, `opencode`, `acp`)."""

    def __init__(
        self,
        state_dir: Path,
        *,
        drivers_config: dict[str, dict[str, Any]] | None = None,
        codex_runtime=None,
        codex_tasks=None,
        home: str | None = None,
        binary: str | None = None,
        app_socket: str | None = None,
        bus_dir: str | None = None,
        config_path: str | None = None,
    ):
        self.state_dir = Path(state_dir)
        self.store = SessionOverlayStore(self.state_dir)
        self.drivers_config = dict(drivers_config or {})
        self._drivers: dict[str, SessionDriver] = {
            "codex": CodexDriver(
                runtime=codex_runtime,
                tasks=codex_tasks,
                driver_config=self.drivers_config.get("codex"),
                home=home,
                binary=binary,
                app_socket=app_socket,
                state_dir=str(self.state_dir),
                bus_dir=bus_dir,
                config_path=config_path,
            ),
        }
        for name, cls in _DETACHED_DRIVER_CLASSES.items():
            self._drivers[name] = cls(
                self.store,
                driver_config=self.drivers_config.get(name),
            )

    def get(self, harness: str) -> SessionDriver:
        canonical = normalize_harness_name(harness)
        driver = self._drivers.get(canonical)
        if driver is None:
            raise ConfigUsageError(f"Unsupported harness: {harness!r}")
        return driver

    def probe_all(self, *, include_version: bool = False) -> dict[str, dict[str, Any]]:
        """Isolate every harness probe so a missing binary never affects any other harness."""
        results: dict[str, dict[str, Any]] = {}
        for name in CANONICAL_HARNESSES:
            try:
                results[name] = self._drivers[name].probe(include_version=include_version)
            except Exception as error:
                results[name] = {
                    "harness": name,
                    "installed": False,
                    "binary": None,
                    "error": str(error),
                    "capabilities": self._drivers[name].capabilities.to_dict(),
                }
        return results

    async def rename(
        self, harness: str, session_id: str, title: str, *, request_id: str | None = None, actor: str | None = None,
    ) -> dict[str, Any]:
        driver = self.get(harness)
        if driver.name == "codex":
            raise ConfigUsageError("Use the native Codex rename route for threads")
        return await driver.rename(session_id, title, request_id=request_id, actor=actor)

    async def list_all_sessions(
        self,
        *,
        harness: str = "all",
        name: str | None = None,
        provider: str | None = None,
        archived: bool = False,
        limit: int | None = None,
        tags: list[str] | None = None,
        origin: str | None = None,
    ) -> dict[str, Any]:
        """List sessions across one or all harnesses, gracefully reporting missing harnesses."""
        tags = validate_filters(tags, origin)
        filters = {"tags": tags, "origin": origin} if tags or origin else {}

        async def list_one(canonical: str) -> list[dict[str, Any]]:
            driver = self.get(canonical)
            return await driver.list_sessions(name=name, provider=provider, archived=archived,
                                              limit=limit, **filters)

        if harness != "all":
            canonical = normalize_harness_name(harness)
            sessions = await list_one(canonical)
            if limit is not None and limit >= 0:
                sessions = sessions[:limit]
            return {"harness": canonical, "sessions": sessions}

        merged: list[dict[str, Any]] = []
        warnings: dict[str, str] = {}
        # 1. Codex live SSOT (isolated so missing codex never blocks other harnesses)
        try:
            codex_probe = self._drivers["codex"].probe()
            if codex_probe.get("installed"):
                codex_rows = await list_one("codex")
                merged.extend(codex_rows)
            else:
                warnings["codex"] = "not installed"
        except Exception as error:
            warnings["codex"] = str(error)

        # 2. All non-Codex overlay sessions
        for h in CANONICAL_HARNESSES:
            if h == "codex":
                continue
            try:
                rows = await list_one(h)
                merged.extend(rows)
            except Exception as error:
                warnings[h] = str(error)

        merged.sort(key=lambda r: float(r.get("updatedAt") or 0.0), reverse=True)
        if limit is not None and limit >= 0:
            merged = merged[:limit]
        out: dict[str, Any] = {"harness": "all", "sessions": merged}
        if warnings:
            out["harnessWarnings"] = warnings
        return out
