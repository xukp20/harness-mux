"""Per-connection ACP session options. Never use an overlay snapshot for writes."""
from __future__ import annotations

from collections.abc import Callable
import time
from typing import Any

from ..config import ConfigUsageError
from ..runtime import RuntimeFailure

Request = Callable[[str, dict[str, Any]], dict[str, Any]]
CATEGORIES = {"model": "model", "acpMode": "mode", "effort": "thought_level", "acpSpeed": "speed"}


def preferences(args: dict) -> dict:
    """Keep only explicit wire preferences, separate from delivery mode and MCP."""
    result = {}
    for key in CATEGORIES:
        value = args.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ConfigUsageError(f"ACP {key} requires a non-empty string")
        result[key] = value
    return result


def _token(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and bool(value.strip())


def _labels(item: dict, redact: Callable[[str], str]) -> dict:
    return {k: redact(item[k])[:256] for k in ("name", "description") if isinstance(item.get(k), str)}


def _choices(items: Any, redact: Callable[[str], str], *, grouped: bool = False) -> list[dict]:
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not grouped and _token(item.get("group")):
            result.append({"group": item["group"], **_labels(item, redact),
                           "options": _choices(item.get("options"), redact, grouped=True)})
        elif _token(item.get("value")):
            result.append({"value": item["value"], **_labels(item, redact)})
    return result


def parse_config_options(items: Any, *, redact: Callable[[str], str] = str) -> list[dict]:
    """Project a complete list, preserving display order and group boundaries."""
    if not isinstance(items, list):
        raise RuntimeFailure("Invalid ACP configOptions list")
    result = []
    for item in items:
        if not isinstance(item, dict) or not _token(item.get("id")):
            continue
        option = {"id": item["id"], **_labels(item, redact)}
        for key in ("category", "type"):
            if _token(item.get(key)):
                option[key] = item[key]
        current = item.get("currentValue")
        if option.get("type") == "select":
            option["options"] = _choices(item.get("options"), redact)
            if _token(current):
                option["currentValue"] = current
        elif option.get("type") == "boolean" and isinstance(current, bool):
            option["currentValue"] = current
        result.append(option)
    return result


def _values(option: dict) -> list:
    if option.get("type") == "boolean":
        return [True, False]
    return [entry["value"] for item in option.get("options", []) for entry in item.get("options", [item])]


class OptionFailure(RuntimeFailure):
    def __init__(self, category: str, applied: dict, available: dict):
        super().__init__(f"ACP configuration failed for {category} before prompt")
        self.details = {"applied": dict(applied), "failedOption": category,
                        "availableValues": available, "promptSent": False}


class OptionState:
    """Own the newest list in wire order, including notifications during a setter."""

    def __init__(self, *, legacy_set_model: bool = False, clock=time.time, redact: Callable[[str], str] = str):
        self.redact = redact
        self.legacy_set_model = legacy_set_model is True
        self.clock = clock
        self.options: list[dict] | None = None
        self.source = "unknown"
        self.observed_at = None
        self.modes: dict = {}
        self.models: dict = {}
        self.applied: dict = {}

    def observe(self, result: dict, source: str) -> None:
        if "configOptions" in result:
            self.options = parse_config_options(result["configOptions"], redact=self.redact)
            self.source = source
            self.observed_at = self.clock()
        for key, field in (("modes", "Mode"), ("models", "Model")):
            data = result.get(key)
            if not isinstance(data, dict):
                continue
            current, available, ident = f"current{field}Id", f"available{field}s", f"{field.lower()}Id"
            rows = data.get(available)
            state = {}
            if isinstance(rows, list):
                state[available] = [{ident: row[ident], **_labels(row, self.redact)} for row in rows
                                    if isinstance(row, dict) and _token(row.get(ident))]
            if _token(data.get(current)):
                state[current] = data[current]
            setattr(self, key, state)
        if _token(result.get("currentModeId")):
            current = result["currentModeId"]
            self.modes = {**self.modes, "currentModeId": current}
            modes = [o for o in self.options or [] if o.get("category") == "mode"]
            if len(modes) == 1 and modes[0].get("type") == "select":
                self.options = [{**o, "currentValue": current} if o is modes[0] else o for o in self.options]
                self.source = source
                self.observed_at = self.clock()

    def snapshot(self) -> dict:
        return {"acpConfigOptions": self.options, "acpConfigSource": self.source,
                "acpConfigObservedAt": self.observed_at, "acpModes": self.modes, "acpModels": self.models}

    def _resolve(self, category: str, raw: str) -> tuple[str, dict, bool]:
        if self.options is None:
            if category == "model" and self.legacy_set_model:
                return "session/set_model", {"modelId": raw}, self.models.get("currentModelId") == raw
            if category == "mode" and self.modes:
                ids = [row["modeId"] for row in self.modes.get("availableModes", [])]
                if raw in ids or raw == self.modes.get("currentModeId"):
                    return "session/set_mode", {"modeId": raw}, self.modes.get("currentModeId") == raw
                raise OptionFailure(category, self.applied, {"modeId": ids})

        candidates = [o for o in self.options or [] if o.get("category") == category]
        matches = []
        for option in candidates:
            value: str | bool = raw
            params = {"configId": option["id"]}
            if option.get("type") == "boolean":
                if raw not in ("true", "false"):
                    continue
                value = raw == "true"
                params["type"] = "boolean"
            if value in _values(option):
                matches.append((option, {**params, "value": value}))
        if len(matches) != 1:
            raise self.failure(category)
        option, params = matches[0]
        if sum(o["id"] == option["id"] for o in self.options or []) != 1:
            raise self.failure(category)
        return "session/set_config_option", params, option.get("currentValue") == params["value"]

    def configure(self, session_id: str, args: dict, request: Request) -> dict:
        targets = [(CATEGORIES[k], value) for k, value in preferences(args).items()]
        for category, raw in targets:
            method, params, current = self._resolve(category, raw)
            if current:
                continue
            before = self.options
            previous_modes = self.modes
            try:
                result = request(method, {"sessionId": session_id, **params})
                if (not isinstance(result, dict) or "error" in result
                        or result.get("sessionId", session_id) != session_id):
                    raise RuntimeFailure("Invalid ACP setter result")
                self.observe(result, method)
            except (RuntimeError, OSError):
                raise self.failure(category) from None
            if method == "session/set_config_option":
                if self.options is before or not self._resolve(category, raw)[2]:
                    raise self.failure(category)
            elif method == "session/set_mode":
                if self.modes is previous_modes:
                    self.modes = {**self.modes, "currentModeId": raw}
            else:
                self.models["currentModelId"] = raw
            self.applied[category] = params.get("value", raw)

        # Later setters can remove or reset an earlier selection. Never retry or roll back.
        for category, raw in targets:
            if not self._resolve(category, raw)[2]:
                raise self.failure(category)
        return dict(self.applied)

    def failure(self, category: str) -> OptionFailure:
        available = {o["id"]: _values(o) for o in self.options or [] if o.get("category") == category}
        return OptionFailure(category, self.applied, available)
