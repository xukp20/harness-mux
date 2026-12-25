"""Layer 1 SessionDriver abstractions, error hierarchy, and unified command routing."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol

from ..attribution import Attribution
from ..config import CANONICAL_HARNESSES, ConfigUsageError, normalize_harness_name


class HarnessNotInstalledError(ConfigUsageError):
    """Raised when an explicitly requested harness CLI binary is not available (CLI exit 2)."""

    def __init__(
        self,
        harness: str,
        message: str | None = None,
        *,
        searched_paths: list[str] | None = None,
        install_hint: str | None = None,
    ):
        self.harness = harness
        self.searched_paths = list(searched_paths or [])
        self.install_hint = install_hint
        detail = message or f"Harness '{harness}' binary is not installed or could not be found."
        if install_hint:
            detail = f"{detail} {install_hint}"
        super().__init__(detail)


class UnsupportedCapabilityError(ConfigUsageError):
    """Raised when a harness does not support the requested operation or option (CLI exit 2)."""

    def __init__(self, harness: str, capability: str, message: str | None = None):
        self.harness = harness
        self.capability = capability
        super().__init__(
            message or f"Harness '{harness}' does not support capability '{capability}'"
        )


class DriverDeliveryUnknownError(RuntimeError):
    """Raised when a mutating driver turn's delivery state cannot be confirmed (CLI exit 7)."""

    def __init__(
        self,
        message: str,
        *,
        harness: str,
        session_id: str | None = None,
        request_id: str | None = None,
    ):
        super().__init__(message)
        self.harness = harness
        self.session_id = session_id
        self.request_id = request_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "delivery_unknown",
            "error": str(self),
            "errorType": type(self).__name__,
            "harness": self.harness,
            "sessionId": self.session_id,
            "requestId": self.request_id,
            "recoveryHint": (
                "Inspect session state with `hmux status --harness "
                f"{self.harness} --session {self.session_id or '<id>'}` and `hmux read` before retrying."
            ),
        }


@dataclass(frozen=True)
class DriverCapabilities:
    harness: str
    transport: str  # "app-server" | "detached-cli"
    supports_create: bool = True
    supports_send: bool = True
    supports_read: bool = True
    supports_status: bool = True
    supports_list: bool = True
    supports_interrupt: bool = True
    supports_fork: bool = False
    supports_multi_provider: bool = False
    supports_model: bool = True
    supports_effort: bool = False
    supports_permission_mode: bool = False
    supports_native_agents: bool = False
    supports_rename: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "transport": self.transport,
            "supportsCreate": self.supports_create,
            "supportsSend": self.supports_send,
            "supportsRead": self.supports_read,
            "supportsStatus": self.supports_status,
            "supportsList": self.supports_list,
            "supportsRename": self.supports_rename,
            "supportsInterrupt": self.supports_interrupt,
            "supportsFork": self.supports_fork,
            "supportsMultiProvider": self.supports_multi_provider,
            "supportsModel": self.supports_model,
            "supportsEffort": self.supports_effort,
            "supportsPermissionMode": self.supports_permission_mode,
            "supportsNativeAgents": self.supports_native_agents,
        }


DRIVER_SESSION_COMMANDS = frozenset({
    "create",
    "send",
    "list",
    "read",
    "status",
    "interrupt",
    "fork",
    "rename",
    "wait",
})

CODEX_ONLY_COMMANDS = frozenset({
    "queue",
    "server",
    "resume",
    "find",
    "reply",
    "models",
    "archive",
    "unarchive",
    "compact",
})

TERMINAL_SESSION_STATUSES = frozenset({
    "completed",
    "idle",
    "failed",
    "interrupted",
    "permission_denied",
    "waitingForInput",
    "delivery_unknown",
})

ACTIVE_SESSION_STATUSES = frozenset({
    "starting",
    "running",
})


IMPLICIT_FORK_PROMPT = "Continue from forked context."


def decorate_fork_result(result: dict[str, Any], harness: str, message: str | None) -> dict[str, Any]:
    """Describe the original fork, including when replaying a worker's terminal receipt."""
    if harness not in {"codex", "claude", "pi"} or "firstTurnRequested" in result:
        return result
    if harness == "codex" and message is None:
        return {**result, "firstTurnRequested": False, "implicitPrompt": False}
    accepted = result.get("accepted")
    if not isinstance(accepted, bool):
        return {**result, "firstTurnRequested": None, "implicitPrompt": None,
                "forkWarning": "First-turn acceptance is unknown. Check session status and history before retrying."}
    implicit = accepted and message is None
    out = {**result, "firstTurnRequested": accepted, "implicitPrompt": implicit}
    if implicit:
        out["forkWarning"] = f'Fork automatically requested a first turn with "{IMPLICIT_FORK_PROMPT}" and may incur charges.'
    return out


def resolve_driver_route(command: str, harness: str | None) -> tuple[str, bool, str]:
    """Single source of truth routing `(command, harness)` -> `(rpc_op, needs_codex_runtime, canonical_harness)`.

    Preserves 100% backward compatibility with legacy v0.7.x Codex RPC ops while
    routing non-Codex harnesses exclusively to `driver.*` ops without initializing Codex Runtime.
    """
    cmd = (command or "").strip()
    if harness is None or not str(harness).strip():
        canonical = "codex"
    elif str(harness).strip().lower() == "all":
        if cmd != "list":
            raise ConfigUsageError("--harness all is only supported for `list`")
        return ("driver.list", False, "all")
    else:
        canonical = normalize_harness_name(str(harness))

    if canonical == "codex":
        if cmd == "status":
            return ("driver.status", True, "codex")
        if cmd in {"create", "send", "list", "read", "interrupt", "fork", "rename", "resume", "find", "wait", "commit"}:
            needs_rt = cmd != "commit"
            return (cmd, needs_rt, "codex")
        if cmd in CODEX_ONLY_COMMANDS or cmd == "doctor":
            return (cmd, True, "codex")
        raise ConfigUsageError(f"Unsupported command '{cmd}' for harness 'codex'")

    # Non-Codex harnesses (claude, pi, agy, dsh, opencode, acp)
    if cmd in CODEX_ONLY_COMMANDS:
        raise UnsupportedCapabilityError(
            canonical,
            cmd,
            f"Command '{cmd}' is Codex-specific and is not supported by harness '{canonical}'",
        )
    if cmd == "wait":
        return ("driver.wait_peek", False, canonical)
    if cmd == "commit":
        return ("driver.wait_commit", False, canonical)
    if cmd in DRIVER_SESSION_COMMANDS:
        return (f"driver.{cmd}", False, canonical)
    raise ConfigUsageError(f"Unsupported command '{cmd}' for harness '{canonical}'")


class SessionDriver(Protocol):
    name: str
    capabilities: DriverCapabilities

    def probe(self, *, include_version: bool = False) -> dict[str, Any]: ...

    async def create(
        self,
        *,
        title: str | None = None,
        origin: str | None = None,
        tags: list[str] | None = None,
        raw_title: str | None = None,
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
        attribution: Attribution | None = None,
    ) -> dict[str, Any]: ...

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
        attribution: Attribution | None = None,
    ) -> dict[str, Any]: ...

    async def list_sessions(
        self,
        *,
        name: str | None = None,
        provider: str | None = None,
        archived: bool = False,
        tags: list[str] | None = None,
        origin: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]: ...

    async def rename(
        self, session_id: str, title: str, *, request_id: str | None = None, actor: str | None = None,
    ) -> dict[str, Any]: ...

    async def read(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        wait_seconds: float = 0.0,
    ) -> dict[str, Any]: ...

    async def status(self, session_id: str) -> dict[str, Any]: ...

    async def interrupt(self, session_id: str, *, turn_id: str | None = None) -> dict[str, Any]: ...

    async def fork(
        self,
        source_session_id: str,
        *,
        title: str | None = None,
        origin: str | None = None,
        tags: list[str] | None = None,
        raw_title: str | None = None,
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
        attribution: Attribution | None = None,
    ) -> dict[str, Any]: ...


def require_driver_capability(capabilities: DriverCapabilities, capability: str) -> None:
    attr = f"supports_{capability}"
    if not getattr(capabilities, attr, False):
        raise UnsupportedCapabilityError(capabilities.harness, capability)
