"""CodexDriver: equal SessionDriver wrapping Codex native app-server SSOT (zero mirrored overlay)."""
from __future__ import annotations

from contextlib import suppress
from pathlib import Path
import shutil
from typing import Any

from ..config import ConfigUsageError
from ..runtime import Runtime, discover_binary
from ..tasks import Tasks
from .base import DriverCapabilities, HarnessNotInstalledError, UnsupportedCapabilityError


class CodexDriver:
    """Wraps existing Codex Runtime + Tasks as one equal Layer 1 SessionDriver.

    Single Source of Truth (SSOT):
      - `sessionId == threadId`
      - Zero mirrored `<stateDir>/sessions/codex/` files!
      - Reads live state directly from Codex app-server.
    """

    name = "codex"
    capabilities = DriverCapabilities(
        harness="codex",
        transport="app-server",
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

    def __init__(
        self,
        *,
        runtime: Runtime | None = None,
        tasks: Tasks | None = None,
        driver_config: dict[str, Any] | None = None,
        home: str | None = None,
        binary: str | None = None,
        app_socket: str | None = None,
        state_dir: str | None = None,
        bus_dir: str | None = None,
        config_path: str | None = None,
    ):
        self._runtime = runtime
        self._tasks = tasks
        self.driver_config = dict(driver_config or {})
        self._rt_kwargs = {
            "home": home,
            "binary": binary or self.driver_config.get("binary"),
            "app_socket": app_socket,
            "state_dir": state_dir,
            "bus_dir": bus_dir,
            "config_path": config_path,
        }

    def _ensure_tasks(self) -> Tasks:
        if self._tasks is not None:
            return self._tasks
        if self._runtime is None:
            try:
                self._runtime = Runtime(
                    self._rt_kwargs["home"],
                    self._rt_kwargs["binary"],
                    self._rt_kwargs["app_socket"],
                    state_dir=self._rt_kwargs["state_dir"],
                    bus_dir=self._rt_kwargs["bus_dir"],
                    config_path=self._rt_kwargs["config_path"],
                    require_binary=True,
                )
            except Exception as error:
                raise HarnessNotInstalledError(
                    "codex",
                    f"Codex binary not available: {error}",
                    install_hint="Install OpenAI Codex CLI or set `hmux config set --driver-binary codex=...`.",
                ) from error
        self._tasks = Tasks(self._runtime)
        return self._tasks

    def probe(self, *, include_version: bool = False) -> dict[str, Any]:
        explicit = self._rt_kwargs.get("binary")
        found: str | None = None
        if explicit and Path(explicit).expanduser().is_file():
            found = str(Path(explicit).expanduser().resolve())
        elif explicit:
            found = shutil.which(explicit)
        if not found:
            with suppress(Exception):
                found = discover_binary(None)
        return {
            "harness": "codex",
            "installed": bool(found),
            "binary": found,
            "version": None,
            "capabilities": self.capabilities.to_dict(),
        }

    @staticmethod
    def _thread_to_session(row: dict[str, Any]) -> dict[str, Any]:
        tid = row.get("id") or row.get("threadId")
        return {
            "harness": "codex",
            "sessionId": tid,
            "nativeSessionId": tid,
            "threadId": tid,
            "title": row.get("name") or row.get("title"),
            "provider": row.get("modelProvider") or row.get("provider"),
            "cwd": row.get("cwd"),
            "status": row.get("status") or "idle",
            "updatedAt": row.get("updatedAt"),
            "archived": bool(row.get("archived", False)),
            "ssot": "app-server",
        }

    async def create(
        self,
        *,
        title: str | None = None,
        cwd: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        ephemeral: bool = False,
        message: str | None = None,
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        if permission_mode is not None:
            raise UnsupportedCapabilityError("codex", "permission_mode")
        if ephemeral:
            raise UnsupportedCapabilityError(
                "codex",
                "ephemeral",
                "Codex threads are persisted by app-server and do not support --ephemeral",
            )
        tasks = self._ensure_tasks()
        res = await tasks.create(
            provider=provider, title=title, cwd=cwd, model=model, effort=effort, context={}
        )
        res["harness"] = "codex"
        res["sessionId"] = res["threadId"]
        res["nativeSessionId"] = res["threadId"]
        if message is not None:
            row = {"id": res["threadId"], "modelProvider": res["provider"]}
            receipt = await tasks.send(row, message, model=model, effort=effort, message_id=request_id)
            res.update(receipt)
            if wait:
                res.update(await tasks.wait(row, receipt["turnId"], timeout))
        return res

    async def send(
        self,
        session_id: str,
        message: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        if permission_mode is not None:
            raise UnsupportedCapabilityError("codex", "permission_mode")
        tasks = self._ensure_tasks()
        row = await tasks.resolve(thread=session_id, provider=provider, ensure_catalog=True)
        res = await tasks.send(row, message, model=model, effort=effort, message_id=request_id)
        res["harness"] = "codex"
        res["sessionId"] = row["id"]
        if wait:
            res.update(await tasks.wait(row, res["turnId"], timeout))
        return res

    async def list_sessions(
        self,
        *,
        name: str | None = None,
        provider: str | None = None,
        archived: bool = False,
    ) -> list[dict[str, Any]]:
        tasks = self._ensure_tasks()
        rows = await tasks.list(provider, archived)
        if name:
            needle = name.casefold()
            rows = [r for r in rows if needle in (r.get("name") or "").casefold()]
        return [self._thread_to_session(r) for r in rows]

    async def read(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        wait_seconds: float = 0.0,
        read_only: bool = False,
    ) -> dict[str, Any]:
        if cursor is not None:
            raise UnsupportedCapabilityError(
                "codex",
                "cursor",
                "Codex threads do not support --cursor incremental reads; omit --cursor",
            )
        tasks = self._ensure_tasks()
        row = await tasks.resolve(thread=session_id)
        thread = await tasks.read(row)
        return {
            "harness": "codex",
            "sessionId": row["id"],
            "thread": thread,
        }

    async def status(self, session_id: str) -> dict[str, Any]:
        tasks = self._ensure_tasks()
        row = await tasks.resolve(thread=session_id)
        thread = await tasks.read(row)
        turns = thread.get("turns") or []
        latest = turns[-1] if turns else None
        return {
            "harness": "codex",
            "sessionId": row["id"],
            "nativeSessionId": row["id"],
            "threadId": row["id"],
            "provider": row.get("modelProvider"),
            "title": thread.get("name") or row.get("name"),
            "status": (latest.get("status") if isinstance(latest, dict) else None) or "idle",
            "latestTurnId": latest.get("id") if isinstance(latest, dict) else None,
            "turnCount": len(turns),
            "ssot": "app-server",
        }

    async def interrupt(self, session_id: str, *, turn_id: str | None = None) -> dict[str, Any]:
        tasks = self._ensure_tasks()
        row = await tasks.resolve(thread=session_id)
        res = await tasks.interrupt(row, turn_id)
        return {"harness": "codex", "sessionId": row["id"], **res}

    async def fork(
        self,
        source_session_id: str,
        *,
        title: str | None = None,
        cwd: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        message: str | None = None,
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        if permission_mode is not None:
            raise UnsupportedCapabilityError("codex", "permission_mode")
        tasks = self._ensure_tasks()
        source = await tasks.resolve(thread=source_session_id, ensure_catalog=True)
        res = await tasks.create(
            provider=provider, source=source, title=title, cwd=cwd, model=model, effort=effort, context={}
        )
        res["harness"] = "codex"
        res["sessionId"] = res["threadId"]
        if message is not None:
            row = {"id": res["threadId"], "modelProvider": res["provider"]}
            receipt = await tasks.send(row, message, model=model, effort=effort, message_id=request_id)
            res.update(receipt)
            if wait:
                res.update(await tasks.wait(row, receipt["turnId"], timeout))
        return res
