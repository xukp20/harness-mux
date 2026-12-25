"""CodexDriver: equal SessionDriver wrapping Codex native app-server SSOT (zero mirrored overlay)."""
from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import Any
import uuid

from .. import codex_queue, delivery, fork_boundary, organization
from ..attribution import Attribution, fingerprint_fields
from ..config import ConfigUsageError
from ..runtime import Runtime, RuntimeFailure, discover_binary
from ..tasks import Tasks, active_turn, validate_send_mode
from .base import DriverCapabilities, HarnessNotInstalledError, UnsupportedCapabilityError, decorate_fork_result


def validate_permission_mode(harness: str, permission_mode: str | None) -> None:
    if harness == "codex" and permission_mode is not None:
        raise UnsupportedCapabilityError("codex", "permission_mode")


def validate_service_tier(harness: str, service_tier: str | None) -> None:
    if service_tier is not None and harness != "codex":
        raise UnsupportedCapabilityError(harness, "service_tier", f"Harness '{harness}' does not support --service-tier")


async def _send(tasks, row, message, *, mode, model, effort, service_tier, wait, timeout, request_id,
                service_tier_for_turn=None, consumer=None, attribution=None):
    receipt = await delivery.send_with_receipt(
        tasks, row, message, request_id=request_id, mode=mode, model=model, effort=effort,
        service_tier=service_tier, service_tier_for_turn=service_tier_for_turn, consumer=consumer,
        attribution=attribution)
    if wait and receipt.get("status") != "delivery_unknown":
        receipt.update(await tasks.wait(row, receipt["turnId"], timeout))
    return receipt


async def _create_thread(tasks, *, source, provider, title, cwd, model, effort, service_tier,
                         message, mode, wait, timeout, request_id, actor, last_turn_id=None,
                         context=None, consumer=None, attribution=None, origin=None, tags=None, section=None,
                         organization_config=None):
    tags = organization.normalize_tags(tags)

    async def create():
        return await tasks.create(provider=provider, source=source, title=title, cwd=cwd, model=model,
                                  effort=effort, service_tier=service_tier, context=context or {},
                                  origin=origin if origin is not None else ("external" if attribution else "hmux"),
                                  tags=tags, section=section, organization_config=organization_config,
                                  sender=attribution.actor if attribution else actor,
                                  **({"last_turn_id": last_turn_id} if last_turn_id is not None else {}))

    if request_id:
        description = {
            "op": "driver.fork" if source else "driver.create", "source": source["id"] if source else None,
            "provider": provider, "title": title, "cwd": cwd, "model": model, "effort": effort,
            "message": message, "actor": actor, **fingerprint_fields(attribution),
        }
        explicit = {}
        if tags:
            explicit["tags"] = tags
        if section is not None:
            explicit["section"] = section
        if origin is not None:
            explicit["origin"] = origin
        if explicit:
            description["organization"] = explicit
        if message is not None and mode != "followup":
            description["mode"] = mode
        if service_tier is not None:
            description["serviceTier"] = service_tier
        if last_turn_id is not None:
            description["lastTurnId"] = last_turn_id
            if context:
                description["context"] = context
        res = await tasks.mutate(request_id, description, create, first_turn=message is not None)
    else:
        res = await create()
    if last_turn_id is not None:
        res = fork_boundary.guard(res, source["id"], last_turn_id)
    res["harness"] = "codex"
    if res.get("blocked") is True:
        return res
    res["sessionId"] = res["threadId"]
    if source is None:
        res["nativeSessionId"] = res["threadId"]
    if message is not None:
        row = {"id": res["threadId"], "modelProvider": res["provider"]}
        res.update(await _send(tasks, row, message, mode=mode, model=model, effort=effort,
                               service_tier=service_tier, wait=wait, timeout=timeout,
                               request_id=request_id + ":send" if request_id else None, consumer=consumer,
                               attribution=attribution))
    return decorate_fork_result(res, "codex", message) if source is not None else res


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
        # Use the launcher's resolver, including the selected --home, so that
        # doctor never reports a fallback when an explicit binary is missing.
        home = self._rt_kwargs.get("home")
        found: str | None = None
        with suppress(RuntimeFailure, OSError):
            found = discover_binary(self._rt_kwargs.get("binary"), home=Path(home).expanduser() if home else None)
        return {
            "harness": "codex",
            "installed": bool(found),
            "binary": found,
            "version": None,
            "capabilities": self.capabilities.to_dict(),
        }

    @staticmethod
    def _thread_to_session(row: dict[str, Any], *, archived: bool = False) -> dict[str, Any]:
        tid = row.get("id") or row.get("threadId")
        return {
            "harness": "codex",
            "sessionId": tid,
            "nativeSessionId": tid,
            "threadId": tid,
            "title": row.get("name") or row.get("title"),
            "provider": row.get("modelProvider") or row.get("provider"),
            "cwd": row.get("cwd"),
            "status": row.get("status"),
            "updatedAt": row.get("updatedAt"),
            "archived": archived,
            "origin": row.get("origin", "unknown"),
            "tags": row.get("tags", []),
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
        service_tier: str | None = None,
        permission_mode: str | None = None,
        ephemeral: bool = False,
        message: str | None = None,
        mode: str = "followup",
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
        attribution: Attribution | None = None,
        origin: str | None = None,
        tags: list[str] | None = None,
        section: str | None = None,
        organization_config: dict | None = None,
    ) -> dict[str, Any]:
        validate_permission_mode(self.name, permission_mode)
        if ephemeral:
            raise UnsupportedCapabilityError(
                "codex",
                "ephemeral",
                "Codex threads are persisted by app-server and do not support --ephemeral",
            )
        if mode == "queue":
            codex_queue.validate_send_options(mode=mode, message=message, wait=wait, model=model,
                                              effort=effort, service_tier=service_tier)
        if message is not None:
            validate_send_mode(mode, wait=wait, model=model, effort=effort, service_tier=service_tier, allow_steer=False)
        return await _create_thread(
            self._ensure_tasks(), source=None, provider=provider, title=title, cwd=cwd, model=model,
            effort=effort, service_tier=service_tier, message=message, mode=mode, wait=wait, timeout=timeout,
            request_id=request_id, actor=actor, attribution=attribution,
            origin=origin, tags=tags, section=section, organization_config=organization_config,
        )

    async def send(
        self,
        session_id: str,
        message: str,
        *,
        mode: str = "followup",
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
        service_tier_for_turn: str | None = None,
        consumer: str | None = None,
        permission_mode: str | None = None,
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
        attribution: Attribution | None = None,
    ) -> dict[str, Any]:
        validate_permission_mode(self.name, permission_mode)
        validate_send_mode(mode, wait=wait, model=model, effort=effort, service_tier=service_tier)
        codex_queue.validate_send_options(mode=mode, message=message, wait=wait, model=model, effort=effort,
                                          service_tier=service_tier, service_tier_for_turn=service_tier_for_turn)
        tasks = self._ensure_tasks()
        row = await tasks.resolve(thread=session_id, provider=provider, ensure_catalog=True)
        res = await _send(tasks, row, message, mode=mode, model=model, effort=effort,
                          service_tier=service_tier, wait=wait, timeout=timeout, request_id=request_id,
                          service_tier_for_turn=service_tier_for_turn, consumer=consumer, attribution=attribution)
        res["harness"] = "codex"
        res["sessionId"] = row["id"]
        return res

    async def list_sessions(
        self,
        *,
        name: str | None = None,
        provider: str | None = None,
        archived: bool = False,
        limit: int | None = None,
        tags: list[str] | None = None,
        origin: str | None = None,
    ) -> list[dict[str, Any]]:
        tasks = self._ensure_tasks()
        if tags is not None or origin is not None:
            rows = await tasks.list(provider, archived, name=name, limit=limit, tags=tags, origin=origin)
        elif name is None and limit is None:
            rows = await tasks.list(provider, archived)
        else:
            rows = await tasks.list(provider, archived, name=name, limit=limit)
        sessions = []
        for row in rows:
            session = self._thread_to_session(row, archived=archived)
            if organization.is_thread_id(session["threadId"]):
                record = organization.read_codex_record(tasks.runtime.state, tasks.runtime.home, session["threadId"])
                if record:
                    session.update(origin=record["origin"], tags=record["tags"])
            sessions.append(session)
        return sessions

    async def rename(self, session_id: str, title: str, *, provider: str | None = None,
                     request_id: str | None = None) -> dict[str, Any]:
        result = await self._ensure_tasks().rename(session_id, title, provider=provider, request_id=request_id)
        return {**result, "sessionId": session_id, "nativeSessionId": session_id}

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
        thread = await tasks.read(row) if limit is None else await tasks.read(row, limit=limit)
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
        latest = turns[-1] if turns else {}
        active = active_turn(thread) if turns else None
        return {
            "harness": "codex",
            "sessionId": row["id"],
            "nativeSessionId": row["id"],
            "threadId": row["id"],
            "provider": row.get("modelProvider"),
            "title": thread.get("name") or row.get("name"),
            "status": latest.get("status") or "idle",
            "threadStatus": thread.get("status") or row.get("status"),
            "turnStatus": latest.get("status"),
            "latestTurnId": latest.get("id"),
            "lastTurnId": latest.get("id"),
            "activeTurnId": active.get("id") if active else None,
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
        last_turn_id: str | None = None,
        context: dict | None = None,
        consumer: str | None = None,
        title: str | None = None,
        cwd: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
        permission_mode: str | None = None,
        message: str | None = None,
        mode: str = "followup",
        wait: bool = False,
        timeout: float = 3600.0,
        request_id: str | None = None,
        actor: str | None = None,
        attribution: Attribution | None = None,
        origin: str | None = None,
        tags: list[str] | None = None,
        section: str | None = None,
        organization_config: dict | None = None,
    ) -> dict[str, Any]:
        validate_permission_mode(self.name, permission_mode)
        if mode == "queue":
            codex_queue.validate_send_options(mode=mode, message=message, wait=wait, model=model,
                                              effort=effort, service_tier=service_tier)
        if message is not None:
            validate_send_mode(mode, wait=wait, model=model, effort=effort, service_tier=service_tier, allow_steer=False)
        if last_turn_id is not None:
            fork_boundary.check_request(last_turn_id)
            if request_id is None:
                request_id = str(uuid.uuid4())
            elif not codex_queue.nonempty(request_id):
                raise ConfigUsageError("Expected a non-empty request ID")
        tasks = self._ensure_tasks()
        source = await tasks.resolve(thread=source_session_id, ensure_catalog=True)
        return await _create_thread(
            tasks, source=source, provider=provider, title=title, cwd=cwd, model=model,
            effort=effort, service_tier=service_tier, message=message, mode=mode, wait=wait, timeout=timeout,
            request_id=request_id, actor=actor, attribution=attribution, last_turn_id=last_turn_id,
            origin=origin, tags=tags, section=section, organization_config=organization_config,
            context=context, consumer=consumer,
        )
