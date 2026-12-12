"""Native field support inferred only from the connected server's handshake."""
from __future__ import annotations

import re


_MIN_VERSION = (0, 177, 0)
# App Server can use the initialize client name as its release token's origin.
_ORIGIN = r"(?:codex_cli_rs|codex|codex-app-server|codex_app_server|harness_mux)"
_NUMBER = r"(0|[1-9][0-9]{0,8})"
_SERVER = re.compile(rf"{_ORIGIN}/{_NUMBER}\.{_NUMBER}\.{_NUMBER}")
_MARKER = re.compile(r"codex[_a-z0-9-]*/([0-9]+\.[0-9]+\.[0-9]+)", re.I | re.ASCII)


def parse_codex_server_version(user_agent: object) -> tuple[int, int, int] | None:
    """Read one unambiguous release token. The suffix can include a client build."""
    if not isinstance(user_agent, str) or not user_agent.isprintable():
        return None
    first, _, suffix = user_agent.partition(" ")
    match = _SERVER.fullmatch(first)
    if not match:
        return None
    version = first.split("/")[1]
    if any(marker[1] != version for marker in _MARKER.finditer(suffix)):
        return None
    return tuple(map(int, match.groups()))


def _supported(user_agent: object) -> bool:
    version = parse_codex_server_version(user_agent)
    return version is not None and version >= _MIN_VERSION


def supports_use_state_db_only(user_agent: object) -> bool:
    return _supported(user_agent)


def supports_turn_service_tier(user_agent: object) -> bool:
    return _supported(user_agent)


def supports_fork_last_turn(user_agent: object) -> bool:
    return _supported(user_agent)
