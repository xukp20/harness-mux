"""Shared base class for detached-CLI SessionDrivers (claude, pi, agy, dsh)."""
from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any
import uuid

from ..config import ConfigUsageError, VALID_DRIVER_PERMISSION_MODES
from .base import (
    DriverCapabilities,
    HarnessNotInstalledError,
    UnsupportedCapabilityError,
    require_driver_capability,
)
from .runner import (
    interrupt_session_process,
    reconcile_session_liveness,
    spawn_detached_turn,
    wait_for_turn_completion,
)
from .store import SessionOverlayStore


class DetachedCliDriver:
    """Common lifecycle implementation for detached single-turn CLI harnesses."""

    name: str = ""
    capabilities: DriverCapabilities
    env_binary_var: str = ""
    install_hint: str = ""
    prompt_delivery: str = "stdin"  # "stdin" | "argv"
    prompt_flag: str | None = None

    def __init__(
        self,
        store: SessionOverlayStore,
        *,
        driver_config: dict[str, Any] | None = None,
    ):
        self.store = store
        self.driver_config = dict(driver_config or {})

    # ------------------------------------------------------------------
    # Binary discovery (metadata-only by default; no cold --version spawns)
    # ------------------------------------------------------------------

    def candidate_binary_paths(self) -> list[Path]:
        """Override in subclasses to add OS-specific well-known install locations."""
        return []

    def resolve_binary(self) -> tuple[str | None, list[str]]:
        searched: list[str] = []
        cfg_bin = self.driver_config.get("binary")
        if cfg_bin:
            searched.append(str(cfg_bin))
            p = Path(str(cfg_bin)).expanduser()
            if p.is_file():
                return str(p.resolve()), searched
            found = shutil.which(str(cfg_bin))
            if found:
                return found, searched

        if self.env_binary_var:
            env_bin = (os.environ.get(self.env_binary_var) or "").strip()
            if env_bin:
                searched.append(env_bin)
                p = Path(env_bin).expanduser()
                if p.is_file():
                    return str(p.resolve()), searched
                found = shutil.which(env_bin)
                if found:
                    return found, searched

        which_hit = shutil.which(self.name)
        searched.append(f"PATH:{self.name}")
        if which_hit:
            return which_hit, searched

        for candidate in self.candidate_binary_paths():
            searched.append(str(candidate))
            if candidate.is_file():
                return str(candidate), searched

        return None, searched

    def require_binary(self) -> str:
        binary, searched = self.resolve_binary()
        if not binary:
            raise HarnessNotInstalledError(
                self.name,
                searched_paths=searched,
                install_hint=self.install_hint,
            )
        return binary

    def probe(self, *, include_version: bool = False) -> dict[str, Any]:
        binary, searched = self.resolve_binary()
        version: str | None = None
        if binary and include_version:
            with suppress(Exception):
                proc = subprocess.run(
                    [binary, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5.0,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
                )
                out = (proc.stdout or proc.stderr or "").strip().splitlines()
                if out:
                    version = out[0].strip()[:120]
        return {
            "harness": self.name,
            "installed": bool(binary),
            "binary": binary,
            "version": version,
            "searchedPaths": searched if not binary else [],
            "installHint": None if binary else self.install_hint,
            "capabilities": self.capabilities.to_dict(),
        }

    # ------------------------------------------------------------------
    # Subclass hooks
    # ------------------------------------------------------------------

    def native_storage_root(self) -> str | None:
        return None

    def initial_native_session_id(self, session_id: str) -> str | None:
        return None

    def build_cli_args(
        self,
        *,
        session: dict[str, Any],
        is_first_turn: bool,
        fork_from_native_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
    ) -> list[str]:
        raise NotImplementedError

    def build_env_overrides(self, *, session: dict[str, Any]) -> dict[str, str]:
        return {}

    @staticmethod
    def parse_frame(raw_line: str) -> dict[str, Any] | None:
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Option validation
    # ------------------------------------------------------------------

    def _validate_options(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
    ) -> str | None:
        if provider is not None and not self.capabilities.supports_multi_provider:
            raise UnsupportedCapabilityError(
                self.name,
                "multi_provider",
                f"Harness '{self.name}' does not support --provider; omit --provider or use a multi-provider harness (codex, pi)",
            )
        if model is not None and not self.capabilities.supports_model:
            raise UnsupportedCapabilityError(
                self.name,
                "model",
                f"Harness '{self.name}' does not support --model CLI overrides; configure the model in {self.name}'s own profile/config",
            )
        if effort is not None and not self.capabilities.supports_effort:
            raise UnsupportedCapabilityError(
                self.name,
                "effort",
                f"Harness '{self.name}' does not support --effort",
            )
        effective_perm = permission_mode or self.driver_config.get("permissionMode")
        if permission_mode is not None:
            if not self.capabilities.supports_permission_mode:
                raise UnsupportedCapabilityError(
                    self.name,
                    "permission_mode",
                    f"Harness '{self.name}' does not support --permission-mode",
                )
            if permission_mode not in VALID_DRIVER_PERMISSION_MODES:
                raise ConfigUsageError(
                    f"Invalid --permission-mode {permission_mode!r}; "
                    f"expected one of {', '.join(VALID_DRIVER_PERMISSION_MODES)}"
                )
        return effective_perm

    # ------------------------------------------------------------------
    # SessionDriver API
    # ------------------------------------------------------------------

    async def create(
        self,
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
        binary = self.require_binary()
        effective_perm = self._validate_options(
            provider=provider, model=model, effort=effort, permission_mode=permission_mode
        )
        req_id = request_id or str(uuid.uuid4())
        replayed, _ = self.store.begin_receipt(
            req_id,
            harness=self.name,
            op="create",
            fingerprint_payload={
                "title": title,
                "cwd": cwd,
                "provider": provider,
                "model": model,
                "effort": effort,
                "permissionMode": effective_perm,
                "message": message,
                "actor": actor,
            },
        )
        if replayed is not None:
            return replayed

        session_id = uuid.uuid4().hex[:16]
        native_id = self.initial_native_session_id(session_id)
        session = self.store.create_session(
            self.name,
            session_id=session_id,
            native_session_id=native_id,
            native_storage_root=self.native_storage_root(),
            title=title,
            cwd=cwd,
            provider=provider,
            model=model,
            effort=effort,
            permission_mode=effective_perm,
        )
        result: dict[str, Any] = {
            "harness": self.name,
            "sessionId": session["sessionId"],
            "nativeSessionId": session.get("nativeSessionId"),
            "title": session.get("title"),
            "cwd": session["cwd"],
            "provider": session.get("provider"),
            "model": session.get("model"),
            "effort": session.get("effort"),
            "permissionMode": session.get("permissionMode"),
            "created": True,
            "status": "idle",
        }
        if message is None:
            self.store.update_receipt(req_id, state="finished", session_id=session["sessionId"], result=result)
            return result

        turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        cli_args = self.build_cli_args(
            session=session,
            is_first_turn=True,
            provider=provider,
            model=model,
            effort=effort,
            permission_mode=effective_perm,
        )
        try:
            spawned = spawn_detached_turn(
                self.store,
                harness=self.name,
                session_id=session["sessionId"],
                turn_id=turn_id,
                binary=binary,
                cli_args=cli_args,
                prompt=message,
                prompt_delivery=self.prompt_delivery,
                prompt_flag=self.prompt_flag,
                cwd=session["cwd"],
                env_overrides=self.build_env_overrides(session=session),
                request_id=req_id,
                native_storage_root=session.get("nativeStorageRoot"),
                native_session_id=session.get("nativeSessionId"),
            )
        except ConfigUsageError as exc:
            self.store.update_receipt(
                req_id,
                state="finished",
                session_id=session["sessionId"],
                result={**result, "accepted": False, "status": "failed"},
                error=str(exc),
            )
            raise
        result.update(spawned)
        self.store.update_receipt(req_id, state="running", session_id=session["sessionId"], result=result)
        if wait:
            waited = await wait_for_turn_completion(
                self.store, self.name, session["sessionId"], turn_id, timeout=timeout
            )
            result.update(waited)
        return result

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
        binary = self.require_binary()
        session = reconcile_session_liveness(self.store, self.name, session_id)
        if session is None:
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{self.name}'")

        eff_provider = provider if provider is not None else session.get("provider")
        eff_model = model if model is not None else session.get("model")
        eff_effort = effort if effort is not None else session.get("effort")
        eff_perm = self._validate_options(
            provider=provider, model=model, effort=effort, permission_mode=permission_mode
        ) or session.get("permissionMode")

        req_id = request_id or str(uuid.uuid4())
        pre_seq = int(session.get("lastSeq") or 0)
        pre_gen = int(session.get("logGeneration") or 1)
        replayed, _ = self.store.begin_receipt(
            req_id,
            harness=self.name,
            op="send",
            session_id=session_id,
            fingerprint_payload={
                "sessionId": session_id,
                "provider": eff_provider,
                "model": eff_model,
                "effort": eff_effort,
                "permissionMode": eff_perm,
                "message": message,
                "actor": actor,
            },
            extra={"preSeq": pre_seq, "preLogGeneration": pre_gen},
        )
        if replayed is not None:
            return replayed

        is_first = int(session.get("turnCount") or 0) == 0 and not session.get("nativeSessionId")
        turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        cli_args = self.build_cli_args(
            session=session,
            is_first_turn=is_first,
            provider=eff_provider,
            model=eff_model,
            effort=eff_effort,
            permission_mode=eff_perm,
        )
        try:
            spawned = spawn_detached_turn(
                self.store,
                harness=self.name,
                session_id=session_id,
                turn_id=turn_id,
                binary=binary,
                cli_args=cli_args,
                prompt=message,
                prompt_delivery=self.prompt_delivery,
                prompt_flag=self.prompt_flag,
                cwd=session["cwd"],
                env_overrides=self.build_env_overrides(session=session),
                request_id=req_id,
                native_storage_root=session.get("nativeStorageRoot"),
                native_session_id=session.get("nativeSessionId"),
            )
        except ConfigUsageError as exc:
            self.store.update_receipt(
                req_id,
                state="finished",
                session_id=session_id,
                result={"harness": self.name, "sessionId": session_id, "turnId": turn_id, "accepted": False, "status": "failed"},
                error=str(exc),
            )
            raise
        self.store.update_receipt(req_id, state="running", session_id=session_id, result=spawned)
        result = dict(spawned)
        if wait:
            waited = await wait_for_turn_completion(
                self.store, self.name, session_id, turn_id, timeout=timeout
            )
            result.update(waited)
        return result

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
        require_driver_capability(self.capabilities, "fork")
        binary = self.require_binary()
        source = reconcile_session_liveness(self.store, self.name, source_session_id)
        if source is None:
            raise ConfigUsageError(f"Unknown source session '{source_session_id}' for harness '{self.name}'")
        source_native_id = source.get("nativeSessionId")
        if not source_native_id:
            raise ConfigUsageError(
                f"Source session '{source_session_id}' has no nativeSessionId yet; send at least one turn before forking"
            )
        effective_perm = self._validate_options(
            provider=provider, model=model, effort=effort, permission_mode=permission_mode
        ) or source.get("permissionMode")

        req_id = request_id or str(uuid.uuid4())
        replayed, _ = self.store.begin_receipt(
            req_id,
            harness=self.name,
            op="fork",
            session_id=source_session_id,
            fingerprint_payload={
                "sourceSessionId": source_session_id,
                "title": title,
                "cwd": cwd,
                "provider": provider,
                "model": model,
                "effort": effort,
                "permissionMode": effective_perm,
                "message": message,
                "actor": actor,
            },
        )
        if replayed is not None:
            return replayed

        new_sid = uuid.uuid4().hex[:16]
        # Fork inherits source cwd by default so native CLI session storage resolves cleanly.
        target_cwd = cwd or source["cwd"]
        eff_provider = provider if provider is not None else source.get("provider")
        eff_model = model if model is not None else source.get("model")
        eff_effort = effort if effort is not None else source.get("effort")

        session = self.store.create_session(
            self.name,
            session_id=new_sid,
            native_session_id=self.initial_native_session_id(new_sid),
            native_storage_root=source.get("nativeStorageRoot") or self.native_storage_root(),
            title=title or (f"{source['title']} (fork)" if source.get("title") else None),
            cwd=target_cwd,
            provider=eff_provider,
            model=eff_model,
            effort=eff_effort,
            permission_mode=effective_perm,
            parent_session_id=source_session_id,
        )
        result: dict[str, Any] = {
            "harness": self.name,
            "sessionId": new_sid,
            "parentSessionId": source_session_id,
            "forkedFromNativeSessionId": source_native_id,
            "cwd": session["cwd"],
            "created": True,
            "forked": True,
            "status": "idle",
        }
        fork_prompt = message if message is not None else "Continue from forked context."
        turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        cli_args = self.build_cli_args(
            session=session,
            is_first_turn=True,
            fork_from_native_id=source_native_id,
            provider=eff_provider,
            model=eff_model,
            effort=eff_effort,
            permission_mode=effective_perm,
        )
        try:
            spawned = spawn_detached_turn(
                self.store,
                harness=self.name,
                session_id=new_sid,
                turn_id=turn_id,
                binary=binary,
                cli_args=cli_args,
                prompt=fork_prompt,
                prompt_delivery=self.prompt_delivery,
                prompt_flag=self.prompt_flag,
                cwd=session["cwd"],
                env_overrides=self.build_env_overrides(session=session),
                request_id=req_id,
                native_storage_root=session.get("nativeStorageRoot"),
                native_session_id=session.get("nativeSessionId"),
                lock_native_session_id=source_native_id,
            )
        except ConfigUsageError as exc:
            self.store.update_receipt(
                req_id,
                state="finished",
                session_id=new_sid,
                result={**result, "accepted": False, "status": "failed"},
                error=str(exc),
            )
            raise
        result.update(spawned)
        self.store.update_receipt(req_id, state="running", session_id=new_sid, result=result)
        if wait:
            waited = await wait_for_turn_completion(self.store, self.name, new_sid, turn_id, timeout=timeout)
            result.update(waited)
        return result

    async def list_sessions(
        self,
        *,
        name: str | None = None,
        provider: str | None = None,
        archived: bool = False,
    ) -> list[dict[str, Any]]:
        rows = self.store.list_sessions(self.name, name=name, provider=provider)
        reconciled: list[dict[str, Any]] = []
        for row in rows:
            fresh = reconcile_session_liveness(self.store, self.name, row["sessionId"])
            if fresh is not None:
                reconciled.append(fresh)
        return reconciled

    async def status(self, session_id: str) -> dict[str, Any]:
        rec = reconcile_session_liveness(self.store, self.name, session_id)
        if rec is None:
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{self.name}'")
        return rec

    async def read(self, session_id: str, *, limit: int | None = None) -> dict[str, Any]:
        rec = reconcile_session_liveness(self.store, self.name, session_id)
        if rec is None:
            raise ConfigUsageError(f"Unknown session '{session_id}' for harness '{self.name}'")
        events, high_seq, gen = self.store.read_events(self.name, session_id, limit=limit)
        stderr_tail = ""
        err_path = self.store.stderr_path(self.name, session_id)
        if err_path.exists():
            with suppress(OSError):
                size = err_path.stat().st_size
                with err_path.open("rb") as fh:
                    if size > 4096:
                        fh.seek(size - 4096)
                    stderr_tail = fh.read(4096).decode("utf-8", errors="replace")
        return {
            "session": rec,
            "lastSeq": high_seq,
            "logGeneration": gen,
            "events": events,
            **({"stderrTail": stderr_tail} if stderr_tail else {}),
        }

    async def interrupt(self, session_id: str, *, turn_id: str | None = None) -> dict[str, Any]:
        return interrupt_session_process(self.store, self.name, session_id, turn_id=turn_id)
