"""Provider routing and native task operations shared by every sender."""
from __future__ import annotations

from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from . import codex_queue, organization, sections
from .attribution import check_legacy, receipt_fields
from .config import ConfigUsageError, load_user_config
from .inbox import CursorStore, InboxDoorbell, InboxStore, InboxUsageError, match_markers, validate_name
from .mail import MailStore
from .presence import PresenceStore
from .runtime import Endpoint, Runtime, RuntimeFailure
from .state import FileLock, atomic_json, key, locked, read_json
from .transport import RpcError, TransportError


TERMINAL = {"completed", "failed", "interrupted"}
THREAD_OPERATIONS = {"archive": "thread/archive", "unarchive": "thread/unarchive", "compact": "thread/compact/start"}
SOURCE_KINDS = ["cli", "vscode", "exec", "appServer", "subAgent", "subAgentReview", "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]
_INBOX_ERROR_KINDS = frozenset({"blocked", "error", "failed"})
_INBOX_WARNING_KINDS = frozenset({"decision", "policy_decision", "warning", "escalation", "needs_input"})


def text_input(text):
    return [{"type": "text", "text": text}]


def name_of(thread):
    return thread.get("name") or ""


class _ThreadRows(list):
    """Defer reading raw titles until a caller actually performs a name lookup."""
    def __init__(self, rows, runtime):
        super().__init__(rows)
        self.runtime = runtime


def select_name(rows, name, *, exact_only=False):
    index = (organization.scan_codex_index(rows.runtime.state, rows.runtime.home)
             if isinstance(rows, _ThreadRows) else {})
    exact = {x["id"]: x for x in rows if name_of(x) == name
             or index.get(x["id"], x).get("rawTitle") == name}
    if exact_only and not exact:
        raise RuntimeFailure(f"No exact Codex thread name match in the selected catalog: {name}")
    candidates = list(exact.values()) or [x for x in rows if name.casefold() in name_of(x).casefold()]
    if len(candidates) != 1:
        values = [{"id": x["id"], "name": name_of(x), "provider": x.get("modelProvider")} for x in candidates]
        detail = json.dumps(values, ensure_ascii=False)
        if exact_only:
            raise ConfigUsageError(f"Ambiguous Codex thread name '{name}' (matches: {detail})")
        raise RuntimeFailure("Name lookup needs exactly one match: "+detail)
    return candidates[0]


def validate_native_command(op, *, provider=None, thread=None, name=None, request_id=None,
                            actor=None, external=False):
    def nonempty(value):
        return isinstance(value, str) and bool(value.strip())

    if provider is not None and not nonempty(provider):
        raise ConfigUsageError("--provider must be a non-empty string")
    if op == "models":
        return
    if op not in THREAD_OPERATIONS:
        raise ConfigUsageError(f"Unsupported thread operation: {op}")
    if (thread is None) == (name is None) or not nonempty(name if thread is None else thread):
        raise ConfigUsageError("Specify exactly one non-empty Codex thread ID or name")
    if request_id is not None and not nonempty(request_id):
        raise ConfigUsageError("--request-id must be a non-empty string")
    if not isinstance(external, bool):
        raise ConfigUsageError("external must be a boolean")
    if actor is not None and not nonempty(actor):
        raise ConfigUsageError("sender must be a non-empty string")
    if external and actor is None:
        raise RuntimeFailure("External writes require --as or --sender attribution")


def _management_target(rows, thread, name):
    if name is not None:
        return select_name(rows, name, exact_only=True)
    if thread == "last" and rows:
        return rows[0]
    for row in rows:
        if row["id"] == thread:
            return row
    matches = [row for row in rows if row["id"].startswith(thread)]
    if not matches:
        raise RuntimeFailure(f"No matching Codex thread in the selected catalog: {thread}")
    if len(matches) > 1:
        ids = ", ".join(row["id"] for row in matches[:8])
        raise ConfigUsageError(f"Ambiguous thread prefix '{thread}' (matches: {ids})")
    return matches[0]


def active_turn(thread):
    return next((x for x in reversed(thread.get("turns", [])) if x.get("status") == "inProgress"), None)


def _has_active_status(thread):
    status = thread.get("status")
    return isinstance(status, dict) and status.get("type") == "active"


def _check_resume_idle(thread):
    if _has_active_status(thread) or active_turn(thread):
        raise RuntimeFailure("Resume with a message cannot change settings during an active turn")


def validate_send_mode(mode, *, wait=False, model=None, effort=None, service_tier=None, allow_steer=True):
    if mode not in ("followup", "start", "steer", "queue"):
        raise RuntimeFailure("Unknown delivery mode")
    if mode == "steer" and not allow_steer:
        raise RuntimeFailure("Steer requires an active turn")
    if mode == "queue" and wait:
        raise RuntimeFailure("Native queue has no turn ID yet; wait/read the resulting turn separately")
    if mode in ("queue", "steer") and (model or effort or service_tier):
        label = "Native queue" if mode == "queue" else "Steer"
        raise RuntimeFailure(f"{label} cannot change model, effort or service tier")


def _unmaterialized(error: RpcError) -> bool:
    message = str(error).lower()
    return "ephemeral" not in message and any(
        token in message for token in ("not materialized", "list_turns", "no rollout found")
    )


def is_missing_method(error: RpcError, method: str) -> bool:
    # str(error) includes the requested method even on parameter errors.
    code = error.error.get("code")
    message = str(error.error.get("message") or "").lower()
    variant = message.partition("unknown variant")[2].lstrip(" :`'\"")
    return code == -32601 or (code == -32600 and (
        "method not found" in message or "unknown method" in message
        or variant.split(",", 1)[0].split(" ", 1)[0].rstrip("`'\"") == method.lower()
    ))


def _empty_rollout(error):
    message = str(error.error.get("message") or "").lower()
    return (not any(word in message for word in ("ephemeral", "permission", "denied", "cursor", "forbidden"))
            and ("no rollout found" in message or "not materialized" in message))


def _page_data(page, method, seen):
    data = page.get("data") if isinstance(page, dict) else None
    if not isinstance(data, list):
        raise RuntimeFailure(f"Invalid {method} data")
    cursor = page.get("nextCursor")
    if cursor is not None and (not isinstance(cursor, str) or cursor in seen):
        raise RuntimeFailure(f"Invalid or repeated {method} cursor")
    if cursor:
        seen.add(cursor)
    return data, cursor


async def _pages(c, method, params):
    cursor, seen = None, set()
    while True:
        page = await c.request(method, {**params, "limit": 100, "cursor": cursor})
        data, cursor = _page_data(page, method, seen)
        for row in data:
            if method == "thread/loaded/list":
                identifier = row
            else:
                identifier = row.get("id") if isinstance(row, dict) else None
            if not isinstance(identifier, str) or not identifier:
                raise RuntimeFailure(f"Invalid {method} row")
        yield data, cursor
        if not cursor:
            return


async def _candidate_pages(c, params, candidates):
    ids = sorted(candidates)
    for start in range(0, len(ids), 100):
        batch = ids[start:start+100]
        async for rows, cursor in _pages(c, "thread/list", {**params, "includedThreadIds": batch}):
            # Older servers can silently ignore includedThreadIds.
            yield [row for row in rows if row["id"] in batch], cursor


async def _read_turn_window(c, thread_id, limit, *, metadata=None):
    """Fetch complete turns newest first, reversing only the final window."""
    method = "thread/turns/list"
    turns, seen, cursor = {}, set(), None
    while limit is None or len(turns) < limit:
        size = 100 if limit is None else min(100, limit - len(turns))
        try:
            page = await c.request(method, {"threadId": thread_id, "itemsView": "full",
                "sortDirection": "desc", "limit": size, "cursor": cursor})
        except RpcError as error:
            if is_missing_method(error, method):
                from .drivers.base import UnsupportedCapabilityError
                raise UnsupportedCapabilityError("codex", "read_limit",
                    "Codex lacks thread/turns/list. Upgrade Codex or explicitly read legacy history "
                    "without --limit or --last.") from error
            if (cursor is None and _empty_rollout(error) and metadata
                    and metadata.get("id") == thread_id and not metadata.get("ephemeral")):
                return []
            raise
        data, cursor = _page_data(page, method, seen)
        for turn in data:
            if (not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]
                    or not isinstance(turn.get("items"), list) or turn.get("itemsView", "full") != "full"):
                raise RuntimeFailure("Invalid or incomplete thread/turns/list turn")
            turns.setdefault(turn["id"], turn)
            if len(turns) == limit:
                break
        if not cursor:
            break
    return list(reversed(turns.values()))


async def _thread_with_turns(c, thread_id, *, metadata=None):
    try:
        thread = (await c.request("thread/read", {"threadId": thread_id, "includeTurns": True}))["thread"]
    except RpcError as error:
        if is_missing_method(error, "thread/read") or not _empty_rollout(error):
            raise
        thread = {"id": thread_id, "turns": []}
    # An empty rollout can hide an active turn. Only the thread status may be visible.
    if not thread.get("turns") and not _has_active_status(thread):
        if metadata is None:
            metadata = (await c.request("thread/read", {"threadId": thread_id, "includeTurns": False}))["thread"]
        if _has_active_status(metadata):
            thread = {**thread, "status": metadata["status"]}
    return thread


def _snapshot_fields(result, service_tier):
    fields = {k: result[k] for k in ("serviceTier", "settingsUpdated", "warning") if k in result}
    if service_tier not in (None, "default") and "serviceTier" in result and result["serviceTier"] is None:
        warning = f"The model or enabled features may not support service tier {service_tier!r}."
        fields["warning"] = (fields.get("warning", "") + " " + warning).strip()
    return fields


class Tasks:
    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self._mutation = ContextVar("codex_mutation", default=(None, {}))

    @property
    def _doorbell_dir(self) -> Path:
        return getattr(self.runtime, "doorbell_dir", getattr(self.runtime, "run", self.runtime.state / "run"))

    @property
    def _bus_dir(self) -> Path:
        return getattr(self.runtime, "bus_dir", self.runtime.state)

    @property
    def _shared_bus(self) -> bool:
        return bool(getattr(self.runtime, "shared_bus", False))

    @property
    def _node_id(self) -> str:
        return str(getattr(self.runtime, "node_id", "local"))

    @property
    def inboxes(self) -> InboxStore:
        return InboxStore(self._bus_dir, self._doorbell_dir, shared_fs=self._shared_bus, node_id=self._node_id,
                          legacy_dir=getattr(self.runtime, "legacy_run", None))

    @property
    def cursors(self) -> CursorStore:
        return CursorStore(self._bus_dir, self._doorbell_dir, shared_fs=self._shared_bus, node_id=self._node_id)

    @property
    def mail(self) -> MailStore:
        return MailStore(self._bus_dir, shared_fs=self._shared_bus)

    @property
    def presence(self) -> PresenceStore:
        return PresenceStore(self._bus_dir, self._node_id, shared_fs=self._shared_bus)

    async def catalogs(self):
        primary = await self.runtime.catalog()
        endpoints = [primary]
        seen = {primary.socket}
        for path in self.runtime.run.glob("*.json"):
            record = read_json(path)
            if not isinstance(record, dict) or not record.get("provider") or not record.get("socket"):
                continue
            ep = Endpoint(**{k: record.get(k) for k in Endpoint.__dataclass_fields__})
            if ep.socket not in seen:
                endpoints.append(ep)
                seen.add(ep.socket)
        async for service in self.runtime.legacy_services():
            if service.reachable and service.endpoint.socket not in seen:
                endpoints.append(service.endpoint)
                seen.add(service.endpoint.socket)
        return endpoints

    async def models(self, provider=None):
        validate_native_command("models", provider=provider)
        ep = await self.runtime.catalog()
        params = {"includeHidden": False}
        if provider is not None:
            params["modelProvider"] = provider
        models = []
        async with ep.rpc() as c:
            try:
                async for data, _ in _pages(c, "model/list", params):
                    models.extend(data)
            except RpcError as error:
                if not is_missing_method(error, "model/list"):
                    raise
                from .drivers.base import UnsupportedCapabilityError
                raise UnsupportedCapabilityError("codex", "models", "Codex lacks model/list. Upgrade Codex.") from error
        return {"harness": "codex", "provider": provider or ep.provider, "models": models}

    async def loaded_ids(self, c):
        rows = []
        async for data, _ in _pages(c, "thread/loaded/list", {}):
            rows.extend(data)
        return rows

    async def _loaded_rows(self, endpoints, provider, lookup_errors, include):
        loaded, seen = {}, set()
        for endpoint in endpoints:
            try:
                async with endpoint.rpc(timeout=3) as c:
                    for thread_id in dict.fromkeys(await self.loaded_ids(c)):
                        if not include(thread_id):
                            continue
                        try:
                            row = (await c.request("thread/read", {"threadId": thread_id, "includeTurns": False}))["thread"]
                        except RpcError as error:
                            if lookup_errors is not None:
                                lookup_errors.append(error)
                            continue
                        seen.add(thread_id)
                        path = row.get("path")
                        if path and Path(path).resolve().is_relative_to(self.runtime.home/"archived_sessions"):
                            continue
                        if not provider or row.get("modelProvider") == provider:
                            loaded[thread_id] = row
            except (TransportError, RpcError, OSError) as error:
                if lookup_errors is not None:
                    lookup_errors.append(error)
        return loaded, seen

    async def _indexed_old_ids(self, c, params, ids, cutoff):
        # The native ID filter uses only the index. A miss never proves absence.
        valid = []
        for tid in ids:
            with suppress(ValueError):
                if str(uuid.UUID(tid)) == tid:
                    valid.append(tid)
        old = set()
        for start in range(0, len(valid), 100):
            batch = valid[start:start+100]
            try:
                async for rows, _ in _pages(c, "thread/list", {**params, "includedThreadIds": batch}):
                    for row in rows:
                        if row["id"] not in batch:  # Old servers can silently ignore the filter.
                            return None
                        if not isinstance(row.get("updatedAt"), (int, float)) or row["updatedAt"] >= cutoff:
                            return None  # Index and main catalog disagree on the cutoff.
                        old.add(row["id"])
            except RpcError as error:
                if error.error.get("code") in (-32600, -32602) or is_missing_method(error, "thread/list"):
                    return None
                raise
        return old

    async def list(self, provider=None, archived=False, *, name=None, limit=None, lookup_errors=None,
                   tags=None, origin=None):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ConfigUsageError("--limit must be a nonnegative integer")
        tags = organization.normalize_tags(tags)
        if origin is not None and origin not in organization.VALID_ORIGINS:
            raise ConfigUsageError("Invalid organization origin")
        if limit == 0 or (origin == "unknown" and tags):
            return []
        needle = (name or "").casefold()
        candidates = None
        index = {}
        if needle or origin == "unknown":
            index = organization.scan_codex_index(self.runtime.state, self.runtime.home)
        if tags or origin in ("external", "hmux"):
            if needle:
                candidates = {tid for tid, record in index.items()
                              if organization.matches_org_filter(record, tags=tags, origin=origin)}
            else:
                candidates = organization.candidate_codex_ids(self.runtime.state, self.runtime.home,
                                                               tags=tags, origin=origin)
            if not candidates:
                return []

        def include(tid):
            if candidates is not None:
                return tid in candidates
            return origin != "unknown" or tid not in index

        def matches(row):
            if not include(row["id"]):
                return False
            if not needle or needle in name_of(row).casefold():
                return True
            return needle in (index.get(row["id"], {}).get("rawTitle") or "").casefold()

        def updated(row):
            value = row.get("updatedAt")
            return value if isinstance(value, (int, float)) else 0

        endpoints = await self.catalogs()
        params = {"modelProviders": [provider] if provider else [], "archived": archived,
                  "sourceKinds": SOURCE_KINDS, "sortKey": "updated_at"}
        async with endpoints[0].rpc() as c:
            pages = (_pages(c, "thread/list", params) if candidates is None
                     else _candidate_pages(c, params, candidates))
            if archived:
                rows = []
                async for data, _ in pages:
                    rows.extend(row for row in data if matches(row))
                    if candidates is None and limit is not None and len(rows) >= limit:
                        break
                if candidates is not None:
                    rows.sort(key=updated, reverse=True)
                return _ThreadRows(rows[:limit], self.runtime)

            catalog, loaded = {}, None
            tail, cutoff = None, None
            ordered = candidates is None
            async for data, cursor in pages:
                if loaded is None:
                    loaded, loaded_ids = await self._loaded_rows(endpoints, provider, lookup_errors, include)
                for row in data:
                    stamp = row.get("updatedAt")
                    if not isinstance(stamp, (int, float)) or (ordered and tail is not None and stamp > tail):
                        ordered = False
                    tail = stamp
                    catalog[row["id"]] = row
                if not (limit and cursor and data and ordered and len(catalog) >= limit):
                    continue
                # Only seen catalog members establish a lower bound. Live metadata
                # may lower their rank or remove them from a name-filtered result.
                ranked = [loaded.get(tid, row) for tid, row in catalog.items()]
                times = sorted((updated(row) for row in ranked if matches(row)), reverse=True)
                if len(times) < limit or tail >= times[limit-1]:
                    continue
                # Two unseen live rows with equal times could appear in the
                # opposite order in later catalog pages. Locate them before ranking.
                unseen = [updated(row) for tid, row in loaded.items()
                          if tid not in catalog and matches(row) and updated(row) >= times[limit-1]]
                if len(unseen) == len(set(unseen)):
                    cutoff = times[limit-1]
                    break

            # Every create/fork has an initial record, including materialized
            # threads on pages we skipped. Avoid one metadata read per old thread.
            initial = {}
            for path in (self.runtime.state/"initial").glob("*.json"):
                tid = read_json(path).get("threadId")
                if isinstance(tid, str) and tid and include(tid) and tid not in catalog and tid not in loaded_ids:
                    initial[tid] = None
            if cutoff is not None and len(initial) > 8:
                old = await self._indexed_old_ids(c, params, initial, cutoff)
                if old is None:
                    async for data, _ in pages:
                        catalog.update((row["id"], row) for row in data)
                    cutoff = None
                else:
                    for tid in old:
                        initial.pop(tid)
            extras = {}
            for tid in initial:
                if tid in catalog:
                    continue
                try:
                    row = (await c.request("thread/read", {"threadId": tid, "includeTurns": False}))["thread"]
                except RpcError as error:
                    if lookup_errors is not None:
                        lookup_errors.append(error)
                    continue
                path = row.get("path")
                if (path and Path(path).resolve().is_relative_to(self.runtime.home/"sessions")
                        and (not provider or row.get("modelProvider") == provider)):
                    extras[tid] = row
            if cutoff is not None:
                # If initial metadata could enter the top N, make sure it is
                # not a lower-ranked catalog member before supplementing it.
                pending = {tid for tid, row in extras.items() if matches(row) and updated(row) >= cutoff}
                if pending:
                    async for data, _ in pages:
                        for row in data:
                            catalog[row["id"]] = row
                            pending.discard(row["id"])
                        if not pending:
                            break
            catalog.update(loaded)
            for tid, row in extras.items():
                catalog.setdefault(tid, row)
        rows = sorted((row for row in catalog.values() if matches(row)), key=updated, reverse=True)
        return _ThreadRows(rows[:limit], self.runtime)

    async def resolve(self, thread=None, name=None, provider=None, *, ensure_catalog: bool = False):
        if ensure_catalog:
            try:
                await self.catalogs()
            except RuntimeFailure:
                if provider or getattr(self.runtime, "default_provider_mode", "managed") != "app-only":
                    await self.runtime.endpoint(provider or None, start=True)
        if name:
            row = select_name(await self.list(), name)
        elif thread:
            if thread == "last":
                rows = await self.list(provider)
                if not rows:
                    raise ConfigUsageError("No Codex threads found")
                row = rows[0]
            else:
                error = None
                for ep in await self.catalogs():
                    try:
                        async with ep.rpc() as c:
                            row = (await c.request("thread/read", {"threadId": thread, "includeTurns": False}))["thread"]
                        break
                    except (TransportError, RpcError, OSError) as caught:
                        error = caught
                else:
                    # Fallback to unique prefix match across visible Codex threads
                    rows = await self.list(provider)
                    pref = [r for r in rows if str(r.get("id") or "").startswith(thread)]
                    if len(pref) == 1:
                        row = pref[0]
                    elif len(pref) > 1:
                        cands = ", ".join(str(r["id"]) for r in pref[:8])
                        raise ConfigUsageError(
                            f"Ambiguous thread prefix '{thread}' (matches: {cands}); specify a longer prefix or full thread ID"
                        )
                    else:
                        raise RuntimeFailure(f"Cannot read thread {thread}: {error}")
        else:
            raise RuntimeFailure("Specify --thread ID or --name TITLE")
        actual = row.get("modelProvider")
        if not actual:
            raise RuntimeFailure("Thread metadata has no provider ID; refusing to guess")
        if provider and provider != actual:
            raise RuntimeFailure(f"Provider conflict: thread belongs to {actual}, requested {provider}")
        return row

    async def _endpoint_for_row(self, row: dict, *, start: bool = False):
        if hasattr(self.runtime, "endpoint_for_thread"):
            return await self.runtime.endpoint_for_thread(row["modelProvider"], row["id"], start=start)
        return await self.runtime.endpoint(row["modelProvider"], start=start)

    @asynccontextmanager
    async def connection(self, row, *, start=False):
        ep = await self._endpoint_for_row(row, start=start)
        async with ep.rpc() as c:
            yield ep, c

    async def read(self, row, *, limit=None):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ConfigUsageError("--limit must be a nonnegative integer")
        thread_id = row["id"]
        async with self.connection(row) as (_, c):
            legacy = limit is None and row.get("historyMode") != "paginated"
            try:
                thread = (await c.request("thread/read", {"threadId": thread_id, "includeTurns": legacy}))["thread"]
            except RpcError as error:
                if not legacy or is_missing_method(error, "thread/read") or not _empty_rollout(error):
                    raise
                thread = (await c.request("thread/read", {"threadId": thread_id, "includeTurns": False}))["thread"]
                if thread.get("id") != thread_id or thread.get("ephemeral"):
                    raise
                return {**thread, "turns": []}
            if legacy and thread.get("historyMode") != "paginated":
                return thread
            return {**thread, "turns": await _read_turn_window(c, thread_id, limit, metadata=thread)}

    async def turns(self, c, thread_id):
        rows, cursor = [], None
        while True:
            response = await c.request("thread/turns/list", {"threadId": thread_id, "limit": 100,
                "itemsView": "full", "cursor": cursor})
            rows.extend(response["data"])
            cursor = response.get("nextCursor")
            if not cursor:
                return rows

    async def recent_turns(self, c, thread_id, *, stop_at=None, page_size=20, single_page=False):
        """Fetch newest-first turns, stopping as soon as ``stop_at`` appears."""
        rows, cursor = [], None
        while True:
            response = await c.request("thread/turns/list", {"threadId": thread_id, "limit": page_size,
                "itemsView": "full", "cursor": cursor})
            page = response.get("data", [])
            rows.extend(page)
            if single_page or (stop_at is not None and any(t.get("id") == stop_at for t in page)):
                return rows
            cursor = response.get("nextCursor")
            if not cursor:
                return rows

    def binding_path(self, thread):
        return self.runtime.state/"contexts"/(key(thread)+".json")

    def context(self, thread):
        return read_json(self.binding_path(thread), {})

    def initial_path(self, thread):
        return self.runtime.state/"initial"/(key(thread)+".json")

    async def settings(self, c, thread_id):
        current = (await c.request("thread/read", {"threadId": thread_id, "includeTurns": False}))["thread"]
        if current.get("model") is not None:
            return current
        # Before the first user turn, native storage has no model/effort record.
        try:
            page = await c.request("thread/turns/list", {"threadId": thread_id, "limit": 1})
        except RpcError as error:
            if not _unmaterialized(error):
                raise
            page = {}
        if not page.get("data"):
            initial = read_json(self.initial_path(thread_id), {})
            return {**current, "model": initial.get("model"), "reasoningEffort": initial.get("effort")}
        return current

    def save_context(self, thread, config):
        if config:
            atomic_json(self.binding_path(thread), config)

    async def _resume(self, c, row, *, model=None, effort=None, service_tier=None, context=None):
        config = self.context(row["id"])
        loaded = row["id"] in await self.loaded_ids(c)
        current = await self.settings(c, row["id"])
        if loaded:
            if context and any(config.get(k) != v for k,v in context.items()):
                raise RuntimeFailure("A loaded thread cannot reliably change its context limit; fork with the new limit")
            if not model and not effort and service_tier is None:
                # Native resume can reset an empty loaded thread's model to defaults.
                return {"thread": current, "model": current.get("model"),
                    "reasoningEffort": current.get("reasoningEffort"), "alreadyLoaded": True}
            overrides = {"model": model, "effort": effort, "serviceTier": service_tier}
            update = {"threadId": row["id"], **{k: v for k, v in overrides.items() if v is not None}}
            try:
                await c.request("thread/settings/update", update)
            except RpcError as error:
                if not is_missing_method(error, "thread/settings/update"):
                    raise
            else:
                # Update returns {}. Only a separate, override-free resume can confirm the tier.
                try:
                    return await c.request("thread/resume", {"threadId": row["id"], "excludeTurns": True})
                except RpcError as error:
                    if not _unmaterialized(error):
                        raise
                    return {"thread": current, "model": model or current.get("model"),
                        "reasoningEffort": effort or current.get("reasoningEffort"), "settingsUpdated": True}
        if context:
            config = {**config, **context}
        params = {"threadId": row["id"], "excludeTurns": True,
            "approvalPolicy": "never", "sandbox": "danger-full-access"}
        model = model or current.get("model")
        effort = effort or current.get("reasoningEffort")
        if model:
            params["model"] = model
        if service_tier is not None:
            params["serviceTier"] = service_tier
        if effort:
            config = {**config, "model_reasoning_effort": effort}
        if config:
            params["config"] = config
        result = await c.request("thread/resume", params)
        if loaded:
            result["warning"] = "Server lacks thread/settings/update. Legacy thread/resume may ignore loaded thread overrides."
        self.save_context(row["id"], {k:v for k,v in config.items() if k in {"model_context_window", "model_auto_compact_token_limit"}})
        return result

    async def resume(self, row, *, model=None, effort=None, service_tier=None, context=None, with_message=False):
        async with self.connection(row, start=True) as (ep, c):
            if with_message and (model or effort or service_tier):
                metadata = (await c.request("thread/read", {"threadId": row["id"], "includeTurns": False}))["thread"]
                _check_resume_idle(metadata)
                _check_resume_idle(await _thread_with_turns(c, row["id"], metadata=metadata))
            result = await self._resume(c, row, model=model, effort=effort, service_tier=service_tier, context=context)
            return {"threadId": row["id"], "provider": ep.provider,
                "model": result.get("model"), "effort": result.get("reasoningEffort"),
                "context": self.context(row["id"]), "resumed": True, **_snapshot_fields(result, service_tier)}

    async def create(self, *, provider=None, source=None, title=None, cwd=None, model=None, effort=None,
                     service_tier=None, context=None, last_turn_id=None, origin=None, tags=None, section=None,
                     organization_config=None, sender=None):
        save_created, attribution = self._mutation.get()
        if origin is None:
            origin = "external" if attribution else "hmux"
        if origin not in ("external", "hmux"):
            raise ConfigUsageError("Expected creation origin external or hmux")
        tags = organization.normalize_tags(tags)
        if section is not None and (not isinstance(section, str) or not section.strip()):
            raise ConfigUsageError("Expected a section name, id:<UUID> or none")
        if section is not None:
            section = section.strip()
        if organization_config is None and not source and origin == "external":
            organization_config = getattr(self.runtime, "organization", None)
            if organization_config is None and getattr(self.runtime, "config_file", None):
                organization_config = load_user_config(self.runtime.config_file)[1].get("organization")
        settings = organization_config or {}
        automatic = not source and origin == "external" and settings.get("enabled") is True
        if section is None and automatic:
            section = settings.get("codexSection", "Agent Tasks")
        native_title = organization.render_native_title(
            title, settings.get("nativeTitlePrefix") if automatic else None,
            sender=sender or attribution.get("actor"), first_tag=tags[0] if tags else None)
        if last_turn_id is not None:
            from . import fork_boundary
            fork_boundary.check_request(last_turn_id)
            if not source:
                raise ConfigUsageError("--last-turn requires a source thread")
        requested = provider or (source.get("modelProvider") if source else None)
        ep = await self.runtime.endpoint(requested)
        provider = ep.provider

        def checkpoint(tid):
            if save_created is not None:
                save_created(tid, provider)

        config = dict(self.context(source["id"]) if source else {})
        config.update(context or {})
        if effort:
            config["model_reasoning_effort"] = effort
        params = {"approvalPolicy": "never", "sandbox": "danger-full-access", "modelProvider": provider}
        if service_tier is not None:
            params["serviceTier"] = service_tier
        if config:
            params["config"] = config
        if model:
            params["model"] = model
        if cwd:
            params["cwd"] = str(Path(cwd).absolute())
        if source and last_turn_id is None:
            # Fork at a completed turn boundary; do not fork a moving history.
            source_ep = await self._endpoint_for_row(source, start=False)
            async with source_ep.rpc() as sc:
                current = await _thread_with_turns(sc, source["id"])
                if _has_active_status(current) or active_turn(current):
                    raise RuntimeFailure("Fork requires a completed turn boundary; wait or interrupt first")
                settings = await self.settings(sc, source["id"])
                if not model and settings.get("model"):
                    params["model"] = settings["model"]
                if not effort and settings.get("reasoningEffort"):
                    config["model_reasoning_effort"] = settings["reasoningEffort"]
                    params["config"] = config
            params.update({"threadId": source["id"], "excludeTurns": True})
        boundary, details = {}, {}
        async with ep.rpc() as c:
            if last_turn_id is not None:
                async with self.connection(source) as (_, sc):
                    boundary = await fork_boundary.fork(sc, c, source["id"], last_turn_id, params=params,
                                                        checkpoint=checkpoint)
                if not fork_boundary.may_continue(boundary):
                    return boundary
                row = {"id": boundary["childId"], "modelProvider": boundary.get("provider") or provider}
                result = {**boundary, "reasoningEffort": boundary.get("effort")}
            else:
                result = await c.request("thread/fork" if source else "thread/start", params)
                row = result.get("thread") if isinstance(result, dict) else None
                if (not isinstance(row, dict) or not organization.is_thread_id(row.get("id"))
                        or (source and row["id"] == source["id"])):
                    raise TransportError("Cannot verify new Codex thread ID")
                checkpoint(row["id"])
            tid = row["id"]
            if (row.get("modelProvider", provider) != provider or row.get("ephemeral", False) is not False
                    or (source and row.get("forkedFromId") not in (None, source["id"]))):
                raise TransportError("Cannot verify new Codex thread provider, persistence or source")
            if organization.is_thread_id(tid):
                try:
                    organization.create_codex_record(self.runtime.state, self.runtime.home, tid,
                                                     origin=origin, tags=tags, raw_title=title)
                except (OSError, ValueError, RecursionError) as error:
                    details["organizationWarning"] = {"stage": "index", "code": type(error).__name__,
                                                       "retryable": False}
            if native_title:
                try:
                    await self._set_name(c, tid, native_title)
                except (RpcError, TransportError, OSError) as error:
                    reason = "renameFailed" if isinstance(error, RpcError) else "renameUnknown"
                    details["sectionMoveWarning"] = {"stage": "rename", "code": reason, "retryable": False}
                    if last_turn_id is not None:
                        return dict(boundary, **details, status="incomplete", partial=True, blocked=True, reason=reason)
            if section and section != "none":
                move = await sections.organize_created_thread(
                    c, tid, section, provider=provider, lock_dir=sections.section_lock_dir(self.runtime))
                if "sectionMoveWarning" in details and "sectionMoveWarning" in move:
                    details["renameWarning"] = details.pop("sectionMoveWarning")
                details.update(move)
        self.save_context(row["id"], {k:v for k,v in config.items() if k in {"model_context_window", "model_auto_compact_token_limit"}})
        initial = {"threadId": row["id"], "model": result.get("model"),
            "effort": result.get("reasoningEffort"), "serviceTier": result.get("serviceTier")}
        atomic_json(self.initial_path(row["id"]), initial)
        return {**boundary, **initial, "provider": ep.provider, "context": self.context(row["id"]), "created": True,
            **_snapshot_fields(result, service_tier), **details}

    @staticmethod
    async def _set_name(c, tid, title):
        if await c.request("thread/name/set", {"threadId": tid, "name": title}) != {}:
            raise TransportError("Unexpected thread/name/set response. Verify the thread name.")

    async def rename(self, thread_id, title, *, provider=None, request_id=None):
        if not organization.is_thread_id(thread_id):
            raise ConfigUsageError("Rename requires a complete Codex thread UUID")
        if not isinstance(title, str) or not title.strip() or not title.isprintable():
            raise ConfigUsageError("Rename requires a non-empty printable title")
        if request_id is not None and not codex_queue.nonempty(request_id):
            raise ConfigUsageError("Expected a non-empty request ID")

        async def operation():
            row = await self.resolve(thread=thread_id, provider=provider)
            if row.get("id") != thread_id:
                raise RuntimeFailure("Cannot confirm exact Codex thread ID")
            async with self.connection(row) as (_, c):
                await self._set_name(c, thread_id, title)
            result = dict(harness="codex", operation="rename", threadId=thread_id,
                          provider=row["modelProvider"], title=title)
            try:
                organization.rename_codex_record(self.runtime.state, self.runtime.home, thread_id, title)
            except (OSError, ValueError, RecursionError) as error:
                result["organizationWarning"] = {"stage": "index", "code": type(error).__name__, "retryable": False}
            return result

        return await self.mutate(request_id, dict(op="rename", thread=thread_id, title=title, provider=provider),
                                 operation)

    async def _anchor_consumer_before_send(self, c, thread_id, current, *, delivery, consumer):
        if not consumer:
            return
        turns = current.get("turns", [])
        active = active_turn(current)
        if delivery in ("steer", "queue") and active and active.get("id"):
            active_id = active["id"]
            baseline = None
            for idx, turn in enumerate(turns):
                if turn.get("id") == active_id:
                    baseline = turns[idx - 1]["id"] if idx > 0 else None
                    break
            recent = await self.recent_turns(c, thread_id, stop_at=active_id, page_size=5)
            active_full = next((t for t in recent if t.get("id") == active_id), active)
            seen_count = sum(1 for item in active_full.get("items", []) if item.get("type") == "agentMessage")
            await self.cursors.anchor_thread(
                consumer, thread_id, baseline_turn_id=baseline,
                acked_state=None, seen_item_counts={active_id: seen_count},
            )
        else:
            prev = next((turn for turn in reversed(turns) if turn.get("id")), None)
            baseline = prev["id"] if prev else None
            acked = {"turnId": prev["id"], "status": prev.get("status")} if prev else None
            await self.cursors.anchor_thread(
                consumer, thread_id, baseline_turn_id=baseline, acked_state=acked,
            )

    async def send(self, row, message, *, mode="followup", model=None, effort=None, service_tier=None,
                   service_tier_for_turn=None, message_id=None, consumer=None):
        validate_send_mode(mode, model=model, effort=effort, service_tier=service_tier)
        codex_queue.validate_send_options(mode=mode, message=message, model=model, effort=effort,
                                          service_tier=service_tier, service_tier_for_turn=service_tier_for_turn)
        message_id = message_id or str(uuid.uuid4())
        async with self.connection(row, start=True) as (ep, c):
            if service_tier_for_turn is not None:
                codex_queue.require_turn_support(c)
            resumed = await self._resume(c, row)
            if mode == "queue":
                if consumer:
                    current = await _thread_with_turns(c, row["id"])
                    await self._anchor_consumer_before_send(c, row["id"], current, delivery="queue", consumer=consumer)
                return self._record_send(await self._queue(c, ep, row, message, message_id))
            current = await _thread_with_turns(c, row["id"])
            active = active_turn(current)
            if service_tier_for_turn is not None and _has_active_status(resumed["thread"]):
                raise RuntimeFailure("A single-turn service tier requires an idle thread")
            turn_fields = codex_queue.turn_start_fields(c, current, service_tier_for_turn)
            if (_has_active_status(current) or active) and not (active and active.get("id")):
                raise RuntimeFailure("Thread is active but its turn ID is unavailable. Wait for idle or use queue.")
            delivery = mode
            if mode == "followup":
                delivery = "steer" if active else "start"
                validate_send_mode(delivery, model=model, effort=effort, service_tier=service_tier)
            if delivery == "steer":
                if not active:
                    raise RuntimeFailure("Steer requires an active turn")
                await self._anchor_consumer_before_send(c, row["id"], current, delivery="steer", consumer=consumer)
                response = await c.request("turn/steer", {"threadId": row["id"],
                    "expectedTurnId": active["id"], "input": text_input(message), "clientUserMessageId": message_id})
                turn_id = response["turnId"]
            else:
                if active:
                    raise RuntimeFailure("Start requires an idle thread; use followup, steer or queue")
                await self._anchor_consumer_before_send(c, row["id"], current, delivery="start", consumer=consumer)
                params = {"threadId": row["id"], "input": text_input(message), "clientUserMessageId": message_id}
                if model:
                    params["model"] = model
                if effort:
                    params["effort"] = effort
                if service_tier is not None:
                    params["serviceTier"] = service_tier
                response = await c.request("turn/start", {**params, **turn_fields})
                if turn_fields and (not isinstance(response, dict) or not isinstance(response.get("turn"), dict)
                                    or not codex_queue.nonempty(response["turn"].get("id"))):
                    raise TransportError("Invalid turn/start acknowledgement")
                turn_id = response["turn"]["id"]
            result = {"threadId": row["id"], "provider": ep.provider, "turnId": turn_id,
                "delivery": delivery, "clientUserMessageId": message_id, "accepted": True}
            if turn_fields:
                result.update(codex_queue.turn_result_fields(current, turn_id, service_tier_for_turn))
                effective = response["turn"].get("effectiveServiceTierForTurn")
                if codex_queue.nonempty(effective) and result.get("status") != "delivery_unknown":
                    result["effectiveServiceTierForTurn"] = effective
            if consumer:
                result["consumerAnchored"] = consumer
            return self._record_send(result)

    def _record_send(self, result):
        client_id = result.get("clientUserMessageId")
        if result.get("accepted") is True and client_id and organization.is_thread_id(result["threadId"]):
            try:
                organization.append_codex_client_id(self.runtime.state, self.runtime.home, result["threadId"], client_id)
            except (OSError, ValueError, RecursionError) as error:
                result["organizationWarning"] = {"stage": "clientId", "code": type(error).__name__, "retryable": False}
        return result

    async def _queue(self, c, ep, row, message, message_id):
        return await codex_queue.add(c, row, message, message_id,
                                     legacy=lambda: self._legacy_queue(ep, row, message))

    async def _legacy_queue(self, ep, row, message):
        command = [ep.binary, "queue", "--remote", "unix://"+ep.socket, "--thread", row["id"], "--message", message]
        spawn_kwargs = {}
        if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            spawn_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        process = await asyncio.create_subprocess_exec(*command, env={**os.environ, "CODEX_HOME": str(self.runtime.home)},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **spawn_kwargs)
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 30)
        except (Exception, asyncio.CancelledError) as error:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise TransportError("Legacy queue delivery unconfirmed") from error
        if process.returncode != 0:
            raise TransportError("Legacy queue exited without confirming delivery")
        return {"threadId": row["id"], "provider": ep.provider, "delivery": "queue", "accepted": True,
            "queueReceipt": stdout.decode(errors="replace").strip(), "turnId": None}

    async def _confirm_interruptions(self, c, thread_id, turns, deadline, *, target=None, baseline=None):
        # During finalization the native list can briefly report interrupted
        # without a completion time or error. Confirm before advancing a cursor.
        pending = {}
        for i, turn in enumerate(turns):
            if turn["id"] == baseline:
                break
            if target is not None and turn["id"] != target:
                continue
            if (turn.get("status") == "interrupted" and turn.get("completedAt") is None
                    and turn.get("error") is None):
                pending[turn["id"]] = i
        if not pending:
            return True
        delay = .25 if deadline is None else min(.25, deadline - time.monotonic())
        await asyncio.sleep(max(0, delay))
        if deadline is not None and time.monotonic() >= deadline:
            return False
        fresh = await self.recent_turns(c, thread_id, stop_at=next(reversed(pending)))
        for turn in fresh:
            if turn["id"] in pending:
                turns[pending.pop(turn["id"])] = turn
        return not pending

    async def wait(self, row, turn_id=None, timeout=3600):
        deadline = time.monotonic()+timeout if timeout else None
        reconnect_error = None
        while deadline is None or time.monotonic() < deadline:
            try:
                async with self.connection(row) as (_, c):
                    while deadline is None or time.monotonic() < deadline:
                        turns = await self.recent_turns(c, row["id"], stop_at=turn_id, single_page=turn_id is None)
                        if not turn_id:
                            # Native pages are newest-first.
                            if not turns:
                                return {"threadId": row["id"], "status": "idle", "turnId": None}
                            turn_id = turns[0]["id"]
                        if not await self._confirm_interruptions(c, row["id"], turns, deadline, target=turn_id):
                            continue
                        turn = next((t for t in turns if t["id"] == turn_id), None)
                        if turn and turn.get("status") in TERMINAL:
                            return {"threadId": row["id"], "provider": row["modelProvider"], "turnId": turn_id,
                                "status": turn["status"], "turn": turn}
                        if c.pending_requests:
                            return {"threadId": row["id"], "turnId": turn_id, "status": "waitingForInput",
                                "requests": [{"id": v.get("id"), "method": v.get("method")} for v in c.pending_requests.values()]}
                        try:
                            await asyncio.wait_for(c.notifications.get(), timeout=.5)
                        except asyncio.TimeoutError:
                            pass
            except (TransportError, OSError) as error:
                reconnect_error = str(error)
                await asyncio.sleep(.5)
        return {"threadId": row["id"], "turnId": turn_id, "status": "timeout", "lastConnectionError": reconnect_error}

    async def wait_multi(
        self,
        rows: list[dict],
        *,
        driver_sessions: list[dict[str, str]] | None = None,
        inboxes: list[str] | None = None,
        inbox_kinds: list[str] | None = None,
        markers: list[str] | None = None,
        marker_mode: str = "line",
        consumer: str | None = None,
        no_advance: bool = False,
        peek_only: bool = False,
        lease_epoch: int | None = None,
        cancel_event: asyncio.Event | None = None,
        actor: str | None = None,
        timeout: float = 3600,
        idle_timeout: float = 0,
        disconnect_grace: float = 15.0,
        poll_interval: float = 0.5,
        doorbell_mode: str | None = None,
        fanout_group: str | None = None,
        commit_callbacks: list | None = None,
        delivery_checks: list | None = None,
    ) -> dict:
        unique_rows: list[dict] = []
        seen_tids: set[str] = set()
        for row in rows:
            if row["id"] not in seen_tids:
                seen_tids.add(row["id"])
                unique_rows.append(row)
        driver_targets = list(driver_sessions or [])
        channels = list(dict.fromkeys(validate_name(ch, "channel") for ch in (inboxes or [])))
        marker_list = [m for m in (markers or []) if m]
        deadline = time.monotonic() + timeout if timeout else None

        @asynccontextmanager
        async def maybe_lease():
            if consumer:
                async with cursors.lease(consumer, epoch=lease_epoch, fanout_group=fanout_group) as lease_id:
                    yield lease_id
            else:
                yield

        @asynccontextmanager
        async def maybe_doorbell():
            if channels:
                async with InboxDoorbell(
                    self._doorbell_dir,
                    self._bus_dir,
                    channels,
                    poll_interval=poll_interval,
                    hybrid_poll=self._shared_bus,
                    mode=doorbell_mode or getattr(self.runtime, "doorbell_mode", "auto"),
                    socket_dir=getattr(self.runtime, "socket_dir", None),
                    legacy_dir=getattr(self.runtime, "legacy_run", None),
                ) as bell:
                    yield bell
            else:
                yield None

        cursors = self.cursors
        async with maybe_lease() as lease_id:
            baseline_cursor = cursors.load(consumer) if consumer else {"consumer": None, "inboxes": {}, "threads": {}, "sessions": {}}
            working_cursor = copy.deepcopy(baseline_cursor)
            working_cursor.setdefault("sessions", {})
            thread_states: dict[str, dict] = {}
            session_snapshots: dict[str, dict] = {}
            session_idle_since: dict[str, tuple[float | None, int]] = {}
            for row in unique_rows:
                tid = row["id"]
                existing = working_cursor["threads"].get(tid)
                if isinstance(existing, dict):
                    state = {
                        **existing,
                        "baselineTurnId": existing.get("baselineTurnId"),
                        "seenItemCounts": dict(existing.get("seenItemCounts") or {}),
                        "ackedState": existing.get("ackedState"),
                        "disconnected": bool(existing.get("disconnected", False)),
                    }
                else:
                    state = {
                        "_uninitialized": True,
                        "baselineTurnId": None,
                        "seenItemCounts": {},
                        "ackedState": None,
                        "disconnected": False,
                    }
                thread_states[tid] = state
                working_cursor["threads"][tid] = state

            events: list[dict] = []
            seen_event_ids: set[str] = set()
            thread_snapshots: dict[str, dict] = {}
            idle_since: dict[str, tuple[float | None, str | None]] = {}
            wake_event = asyncio.Event()

            def add_event(event: dict):
                if event["id"] not in seen_event_ids:
                    seen_event_ids.add(event["id"])
                    events.append(event)
                    wake_event.set()

            def remaining_time() -> float | None:
                if deadline is None:
                    return None
                return max(0.0, deadline - time.monotonic())

            def scan_inboxes() -> bool:
                found = False
                for ch in channels:
                    cur_seq = int((working_cursor["inboxes"].get(ch) or {}).get("lastSeq") or 0)
                    matched, high_seq = self.inboxes.read(ch, after_seq=cur_seq, kinds=inbox_kinds or None)
                    if matched:
                        for rec in matched:
                            ikind = rec.get("kind", "info")
                            if ikind in _INBOX_ERROR_KINDS:
                                severity = "error"
                            elif ikind in _INBOX_WARNING_KINDS or (
                                ikind == "mail"
                                and isinstance(rec.get("payload"), dict)
                                and rec["payload"].get("priority") == "blocking"
                            ):
                                severity = "warning"
                            else:
                                severity = "info"
                            ev = {
                                "id": rec["id"],
                                "source": "inbox",
                                "kind": "inbox_message",
                                "inboxKind": ikind,
                                "severity": severity,
                                "ts": rec["ts"],
                                "channel": ch,
                                "seq": rec["seq"],
                                "summary": rec["summary"],
                            }
                            for opt in ("sender", "threadId", "phase", "detailsPath", "payload"):
                                if opt in rec:
                                    ev[opt] = rec[opt]
                            add_event(ev)
                            found = True
                        working_cursor["inboxes"][ch] = {"lastSeq": max(cur_seq, high_seq)}
                return found

            def evaluate_thread(row: dict, turns: list[dict], pending_requests: dict, provider_thread_count: int):
                tid = row["id"]
                provider = row["modelProvider"]
                state = thread_states[tid]
                latest = turns[0] if turns else None
                latest_id = latest["id"] if latest else None
                latest_status = latest.get("status") if latest else "idle"
                thread_snapshots[tid] = {"provider": provider, "status": latest_status, "latestTurnId": latest_id}

                if state.pop("_uninitialized", False):
                    if not turns:
                        state["baselineTurnId"] = None
                    elif latest_status == "inProgress":
                        state["baselineTurnId"] = turns[1]["id"] if len(turns) > 1 else None
                    elif consumer or marker_list:
                        state["baselineTurnId"] = latest_id
                        state["ackedState"] = {"turnId": latest_id, "status": latest_status}
                    else:
                        state["baselineTurnId"] = turns[1]["id"] if len(turns) > 1 else None

                baseline = state.get("baselineTurnId")
                newer: list[dict] = []
                for turn in turns:
                    if baseline is not None and turn.get("id") == baseline:
                        break
                    newer.append(turn)
                candidates = list(reversed(newer))

                matched_reqs = []
                for req in pending_requests.values():
                    req_tid = (req.get("params") or {}).get("threadId")
                    if req_tid == tid or (req_tid is None and (latest_status == "inProgress" or provider_thread_count == 1)):
                        matched_reqs.append({"id": req.get("id"), "method": req.get("method")})
                if matched_reqs:
                    req_sig = {"turnId": latest_id, "status": "waitingForInput", "requestIds": sorted(str(r["id"]) for r in matched_reqs)}
                    if state.get("ackedState") != req_sig:
                        add_event({
                            "id": f"thr:{tid}:{latest_id or 'none'}:waiting:{','.join(req_sig['requestIds'])}",
                            "source": "thread",
                            "kind": "thread_waiting_for_input",
                            "severity": "error",
                            "ts": time.time(),
                            "threadId": tid,
                            "provider": provider,
                            "turnId": latest_id,
                            "summary": f"Thread waiting for input ({len(matched_reqs)} pending request(s))",
                            "payload": {"requests": matched_reqs},
                        })
                        state["ackedState"] = req_sig

                for turn in candidates:
                    turn_id = turn["id"]
                    status = turn.get("status")
                    agent_msgs = [it for it in turn.get("items", []) if it.get("type") == "agentMessage"]
                    if marker_list:
                        seen_counts = state.setdefault("seenItemCounts", {})
                        prev_count = int(seen_counts.get(turn_id, 0))
                        for idx, item in enumerate(agent_msgs[prev_count:], start=prev_count):
                            text = item.get("text", "")
                            for hit_idx, (m_token, m_line) in enumerate(match_markers(text, marker_list, mode=marker_mode)):
                                add_event({
                                    "id": f"thr:{tid}:{turn_id}:item:{idx}:m:{hit_idx}",
                                    "source": "thread",
                                    "kind": "thread_marker",
                                    "severity": "info",
                                    "ts": time.time(),
                                    "threadId": tid,
                                    "provider": provider,
                                    "turnId": turn_id,
                                    "summary": m_line,
                                    "payload": {"marker": m_token, "line": m_line, "text": text, "itemIndex": idx, "turnStatus": status},
                                })
                        seen_counts[turn_id] = len(agent_msgs)

                    if status in {"failed", "interrupted"}:
                        sig = {"turnId": turn_id, "status": status}
                        if state.get("ackedState") != sig:
                            add_event({
                                "id": f"thr:{tid}:{turn_id}:{status}",
                                "source": "thread",
                                "kind": f"thread_{status}",
                                "severity": "error",
                                "ts": time.time(),
                                "threadId": tid,
                                "provider": provider,
                                "turnId": turn_id,
                                "summary": f"Turn {turn_id} {status}",
                                "payload": {"turn": turn},
                            })
                            state["ackedState"] = sig
                    elif status == "completed" and not marker_list:
                        sig = {"turnId": turn_id, "status": "completed"}
                        if state.get("ackedState") != sig:
                            last_text = agent_msgs[-1].get("text", "") if agent_msgs else ""
                            add_event({
                                "id": f"thr:{tid}:{turn_id}:completed",
                                "source": "thread",
                                "kind": "thread_completed",
                                "severity": "info",
                                "ts": time.time(),
                                "threadId": tid,
                                "provider": provider,
                                "turnId": turn_id,
                                "summary": last_text[:200] if last_text else f"Turn {turn_id} completed",
                                "payload": {"turn": turn},
                            })
                            state["ackedState"] = sig

                    if status in TERMINAL:
                        state["baselineTurnId"] = turn_id
                        state.get("seenItemCounts", {}).pop(turn_id, None)

                is_active = latest_status == "inProgress"
                prev_idle = idle_since.get(tid)
                if is_active:
                    idle_since[tid] = (None, latest_id)
                elif prev_idle is None or prev_idle[1] != latest_id or prev_idle[0] is None:
                    idle_since[tid] = (time.monotonic(), latest_id)
                elif idle_timeout > 0:
                    elapsed = time.monotonic() - prev_idle[0]
                    if elapsed >= idle_timeout:
                        idle_sig = {"turnId": latest_id, "status": "idleTimeout"}
                        if state.get("ackedState") != idle_sig:
                            add_event({
                                "id": f"thr:{tid}:{latest_id or 'empty'}:idle_timeout",
                                "source": "thread",
                                "kind": "thread_idle_timeout",
                                "severity": "warning",
                                "ts": time.time(),
                                "threadId": tid,
                                "provider": provider,
                                "turnId": latest_id,
                                "summary": f"Thread idle for {elapsed:.1f}s without new turn",
                            })
                            state["ackedState"] = idle_sig

            async def watch_inboxes(bell: InboxDoorbell):
                if scan_inboxes():
                    return
                refresh_at = time.monotonic() + 60
                while not wake_event.is_set():
                    rem = remaining_time()
                    if rem is not None and rem <= 0:
                        return
                    step = min(5.0, rem) if rem is not None else 5.0
                    await bell.wait(timeout=step)
                    if scan_inboxes():
                        return
                    if listener is not None and time.monotonic() >= refresh_at:
                        presence.refresh_listener(listener)
                        refresh_at = time.monotonic() + 60

            async def watch_provider_group(provider: str, group_rows: list[dict], fixed_ep=None):
                disconnected_since: float | None = None
                while not wake_event.is_set():
                    rem = remaining_time()
                    if rem is not None and rem <= 0:
                        return
                    try:
                        if fixed_ep is not None:
                            ep = fixed_ep
                        elif len(group_rows) == 1:
                            ep = await self._endpoint_for_row(group_rows[0], start=False)
                        else:
                            ep = await self.runtime.endpoint(provider, start=False)
                        async with ep.rpc() as c:
                            while not wake_event.is_set():
                                rem = remaining_time()
                                if rem is not None and rem <= 0:
                                    return
                                for row in group_rows:
                                    st = thread_states[row["id"]]
                                    stop_at = None if st.get("_uninitialized") else st.get("baselineTurnId")
                                    try:
                                        turns = await self.recent_turns(
                                            c, row["id"], stop_at=stop_at,
                                            single_page=bool(st.get("_uninitialized")),
                                        )
                                        if not await self._confirm_interruptions(
                                            c, row["id"], turns, deadline, baseline=stop_at,
                                        ):
                                            continue
                                    except RpcError as rpc_err:
                                        err_sig = {"turnId": None, "status": "rpcError", "message": str(rpc_err)}
                                        thread_snapshots[row["id"]] = {
                                            "provider": provider,
                                            "status": "error",
                                            "latestTurnId": thread_snapshots.get(row["id"], {}).get("latestTurnId"),
                                        }
                                        if st.get("ackedState") != err_sig:
                                            add_event({
                                                "id": f"thr:{row['id']}:rpc_error:{key(str(rpc_err))[:8]}",
                                                "source": "thread",
                                                "kind": "thread_error",
                                                "severity": "error",
                                                "ts": time.time(),
                                                "threadId": row["id"],
                                                "provider": provider,
                                                "summary": str(rpc_err),
                                            })
                                            st["ackedState"] = err_sig
                                        continue
                                    if disconnected_since is not None or st.get("disconnected"):
                                        disconnected_since = None
                                        if st.get("disconnected"):
                                            st["disconnected"] = False
                                            add_event({
                                                "id": f"thr:{row['id']}:recovered:{int(time.time() * 1000)}",
                                                "source": "thread",
                                                "kind": "thread_recovered",
                                                "severity": "info",
                                                "ts": time.time(),
                                                "threadId": row["id"],
                                                "provider": provider,
                                                "summary": f"Reconnected to {provider} endpoint",
                                            })
                                    evaluate_thread(row, turns, c.pending_requests, len(group_rows))
                                if wake_event.is_set():
                                    return
                                wait_for_tick = poll_interval if rem is None else min(poll_interval, rem)
                                if wait_for_tick <= 0:
                                    return
                                try:
                                    await asyncio.wait_for(c.notifications.get(), timeout=wait_for_tick)
                                    while not c.notifications.empty():
                                        c.notifications.get_nowait()
                                except asyncio.TimeoutError:
                                    pass
                    except (TransportError, RuntimeFailure, OSError) as error:
                        now = time.monotonic()
                        disconnected_since = disconnected_since or now
                        if now - disconnected_since >= disconnect_grace:
                            for row in group_rows:
                                st = thread_states[row["id"]]
                                thread_snapshots[row["id"]] = {
                                    "provider": provider,
                                    "status": "disconnected",
                                    "latestTurnId": thread_snapshots.get(row["id"], {}).get("latestTurnId"),
                                }
                                if not st.get("disconnected"):
                                    st["disconnected"] = True
                                    add_event({
                                        "id": f"thr:{row['id']}:disconnected:{int(disconnected_since * 1000)}",
                                        "source": "thread",
                                        "kind": "thread_disconnected",
                                        "severity": "error",
                                        "ts": time.time(),
                                        "threadId": row["id"],
                                        "provider": provider,
                                        "summary": str(error),
                                    })
                            if wake_event.is_set():
                                return
                        rem = remaining_time()
                        if rem is not None and rem <= 0:
                            return
                        await asyncio.sleep(min(poll_interval, rem) if rem is not None else poll_interval)

            async with maybe_doorbell() as bell:
                presence_agent = actor or consumer
                presence = self.presence
                listener = None
                if presence_agent or channels:
                    listener = presence.touch(
                        presence_agent,
                        channels=channels,
                        armed=True,
                        socket_paths=bell.socket_paths if bell is not None else [],
                        doorbell=bell.declaration(self._node_id) if bell is not None else None,
                        ttl=max(300.0, float(timeout or 300.0)),
                    )
                watcher_tasks: list[asyncio.Task] = []
                if driver_targets:
                    from .drivers.store import SessionOverlayStore
                    from .drivers.wait import evaluate_driver_sessions

                    drv_store = SessionOverlayStore(self.runtime.state)

                    async def watch_driver_sessions():
                        drv_poll = min(poll_interval, 0.15)
                        while not wake_event.is_set():
                            batch, snaps = evaluate_driver_sessions(
                                drv_store,
                                driver_targets,
                                node_id=self._node_id,
                                working_sessions=working_cursor["sessions"],
                                markers=marker_list,
                                marker_mode=marker_mode,
                                consumer=consumer,
                                idle_timeout=idle_timeout,
                                idle_since=session_idle_since,
                            )
                            session_snapshots.update(snaps)
                            for ev in batch:
                                add_event(ev)
                            if wake_event.is_set():
                                return
                            rem = remaining_time()
                            if rem is not None and rem <= 0:
                                return
                            await asyncio.sleep(min(drv_poll, rem) if rem is not None else drv_poll)

                    watcher_tasks.append(asyncio.create_task(watch_driver_sessions(), name="wait-driver-sessions"))
                if bell is not None:
                    watcher_tasks.append(asyncio.create_task(watch_inboxes(bell), name="wait-inboxes"))
                if cancel_event is not None:
                    async def watch_cancel():
                        await cancel_event.wait()
                        wake_event.set()
                    watcher_tasks.append(asyncio.create_task(watch_cancel(), name="wait-cancel"))
                by_endpoint: dict[tuple[str, str | None], tuple[object | None, list[dict]]] = {}
                for row in unique_rows:
                    resolved_ep = None
                    if hasattr(self.runtime, "endpoint_for_thread"):
                        try:
                            resolved_ep = await self.runtime.endpoint_for_thread(
                                row["modelProvider"], row["id"], start=False
                            )
                        except RuntimeFailure as err:
                            if "loaded in both" in str(err):
                                raise
                            resolved_ep = None
                        except (TransportError, RpcError, OSError):
                            resolved_ep = None
                    group_key = (row["modelProvider"], resolved_ep.socket if resolved_ep is not None else None)
                    entry = by_endpoint.get(group_key)
                    if entry is None:
                        by_endpoint[group_key] = (resolved_ep, [row])
                    else:
                        entry[1].append(row)
                for (provider, sock_key), (ep_obj, group_rows) in by_endpoint.items():
                    label = f"{provider}:{key(sock_key)[:6]}" if sock_key else provider
                    watcher_tasks.append(asyncio.create_task(
                        watch_provider_group(provider, group_rows, fixed_ep=ep_obj),
                        name=f"wait-provider-{label}",
                    ))

                def wake_on_failure(task):
                    if not task.cancelled() and task.exception() is not None:
                        wake_event.set()

                for task in watcher_tasks:
                    task.add_done_callback(wake_on_failure)
                try:
                    rem = remaining_time()
                    if rem is None:
                        await wake_event.wait()
                    elif rem > 0:
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(wake_event.wait(), timeout=rem)
                finally:
                    for task in watcher_tasks:
                        task.cancel()
                    try:
                        results = await asyncio.gather(*watcher_tasks, return_exceptions=True)
                    finally:
                        if listener is not None:
                            presence.disarm(listener["instanceId"], listener_id=listener["listenerId"])
                for result in results:
                    if isinstance(result, Exception):
                        raise result
                if channels and not (cancel_event and cancel_event.is_set()):
                    scan_inboxes()

            for st in thread_states.values():
                st.pop("_uninitialized", None)

            if cancel_event is not None and cancel_event.is_set() and not events:
                return {
                    "status": "cancelled",
                    "worst": "info",
                    "events": [],
                    "threads": thread_snapshots,
                    "cursor": {"consumer": consumer, "advanced": False},
                }

            def commit():
                cursors.commit_changes(consumer, lease_id, baseline_cursor, working_cursor)

            def check_delivery():
                cursors.verify_lease(consumer, lease_id)

            if events:
                severities = {e.get("severity", "info") for e in events}
                worst = "error" if "error" in severities else ("warning" if "warning" in severities else "info")
                commit_token = None
                has_local_layer1 = bool(unique_rows or driver_targets)
                if consumer:
                    if peek_only and not no_advance:
                        commit_token = await asyncio.to_thread(
                            cursors.stage_commit, self.runtime.state if has_local_layer1 else self._bus_dir,
                            consumer, lease_id, baseline_cursor, working_cursor, bus_only=not has_local_layer1,
                        )
                    else:
                        await asyncio.to_thread(check_delivery)
                    if delivery_checks is not None:
                        delivery_checks.append(check_delivery)
                    if not peek_only and not no_advance:
                        if commit_callbacks is not None:
                            commit_callbacks.append(commit)
                        else:
                            await asyncio.to_thread(commit)
                out = {
                    "status": "events",
                    "worst": worst,
                    "events": events,
                    "threads": thread_snapshots,
                    **({"sessions": session_snapshots} if session_snapshots else {}),
                    "cursor": {
                        "consumer": consumer,
                        "advanced": bool(consumer and not no_advance and not peek_only),
                        **({"peek": True} if peek_only else {}),
                    },
                }
                if commit_token is not None:
                    out["commitToken"] = commit_token
                return out
            return {
                "status": "timeout",
                "worst": "info",
                "events": [],
                "threads": thread_snapshots,
                **({"sessions": session_snapshots} if session_snapshots else {}),
                "cursor": {"consumer": consumer, "advanced": False},
            }

    async def interrupt(self, row, turn_id=None):
        async with self.connection(row) as (_, c):
            current = (await c.request("thread/read", {"threadId": row["id"], "includeTurns": True}))["thread"]
            active = active_turn(current)
            if not active or (turn_id and turn_id != active["id"]):
                raise RuntimeFailure("No matching active turn to interrupt")
            await c.request("turn/interrupt", {"threadId": row["id"], "turnId": active["id"]})
            return {"threadId": row["id"], "turnId": active["id"], "interruptRequested": True}

    async def manage_thread(self, op, *, thread=None, name=None, provider=None, request_id=None,
                            actor=None, external=False):
        description = dict(op=op, thread=thread, name=name, provider=provider, actor=actor, external=external)
        validate_native_command(**description, request_id=request_id)
        method = THREAD_OPERATIONS[op]

        async def operation():
            # Resolve mutable selectors only after checking the original request receipt.
            lookup_errors = []
            rows = await self.list(provider, archived=op == "unarchive", lookup_errors=lookup_errors)
            if lookup_errors and (thread in (None, "last") or not any(r["id"] == thread for r in rows)):
                raise RuntimeFailure("Incomplete Codex thread catalog. Specify a full --thread ID.") from lookup_errors[0]
            row = _management_target(rows, thread, name)
            tid, owner = row["id"], row.get("modelProvider")
            if not owner or (provider and provider != owner):
                raise RuntimeFailure("Missing or conflicting Codex thread provider")
            async with self.connection(row, start=False) as (_, c):
                if op != "unarchive":
                    await self._check_management_idle(c, op, tid, owner)
                try:
                    response = await c.request(method, {"threadId": tid})
                except RpcError as error:
                    if not is_missing_method(error, method):
                        raise
                    from .drivers.base import UnsupportedCapabilityError
                    raise UnsupportedCapabilityError("codex", op, f"Codex does not support {method}") from error
            valid = response == {}
            if op == "unarchive":
                restored = response.get("thread") if isinstance(response, dict) else None
                valid = (isinstance(restored, dict) and restored.get("id") == tid
                         and restored.get("modelProvider") == owner)
            if not valid:
                raise TransportError(f"Unexpected {method} response. Verify the outcome before retrying.")
            result = dict(harness="codex", operation=op, threadId=tid, provider=owner, actor=actor, external=external)
            if op == "compact":
                return {**result, "accepted": True, "completion": "unknown"}
            return {**result, "archived": op == "archive"}

        return await self.mutate(request_id, description, operation)

    async def _check_management_idle(self, c, op, tid, owner):
        metadata = (await c.request("thread/read", {"threadId": tid, "includeTurns": False}))["thread"]
        if metadata.get("id") != tid or metadata.get("modelProvider") != owner:
            raise RuntimeFailure("Thread identity or provider changed during lookup")
        if op == "compact" and tid not in await self.loaded_ids(c):
            raise RuntimeFailure("Compact requires a loaded thread. Explicitly resume it first.")

        def check_status(snapshot):
            status = snapshot.get("status", metadata.get("status"))
            kind = status.get("type") if isinstance(status, dict) else status
            if isinstance(status, dict) and status.get("activeFlags"):
                raise RuntimeFailure(f"Cannot {op} thread {tid} while it has active flags")
            if kind != "idle" and not (kind == "notLoaded" and op == "archive"):
                raise RuntimeFailure(f"Cannot {op} thread {tid} with status {kind or 'unknown'}")
            if active_turn(snapshot):
                raise RuntimeFailure(f"Cannot {op} thread {tid} during an active turn")

        check_status(metadata)
        if metadata.get("historyMode") == "paginated":
            check_status({"turns": await _read_turn_window(c, tid, 1)})
        else:
            check_status(await _thread_with_turns(c, tid, metadata=metadata))

    def check_external_receipts(self, request_id, *, first_turn=False):
        # Check before resolving mutable selectors or creating a thread. A child receipt may
        # outlive its parent after GC. mutate() checks again under the corresponding lock.
        for rid in (request_id, request_id + ":send") if first_turn else (request_id,):
            check_legacy(read_json(self.runtime.state / "receipts" / (key(rid) + ".json")), True)

    async def mutate(self, request_id, description, operation, *, bus_only=False, receipt_meta=None, first_turn=False):
        request_id = request_id or str(uuid.uuid4())
        protected = receipt_meta is not None or description.get("op") in codex_queue.MANAGEMENT_OPS
        root = self._bus_dir if bus_only else self.runtime.state
        path = root/"receipts"/(key(request_id)+".json")
        # Preserve the v0.4.2 fingerprint bytes for shared-directory retries.
        fingerprint = hashlib.sha256(json.dumps(description, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        async with locked(path.with_suffix(".lock"), timeout=60, shared_fs=bus_only and self._shared_bus,
                          legacy_flock=True):
            previous = read_json(path)
            if previous:
                check_legacy(previous, "attribution" in description)
                if previous["fingerprint"] != fingerprint:
                    raise RuntimeFailure("Request ID already belongs to a different operation")
                if previous["state"] == "succeeded":
                    return {**previous["result"], "requestId": request_id, "reusedReceipt": True}
                if protected and previous["state"] in ("pending", "uncertain", "delivery_unknown"):
                    raise TransportError("Delivery unconfirmed. Check the retained request ID.")
                raise RuntimeFailure(f"Request {request_id} is {previous['state']}; inspect thread/history and receipt {path}, do not blindly resend")
            # GC may remove the parent while the first turn is still retained. Refuse
            # under the parent lock, before reserving the ID or creating another thread.
            if first_turn and (path.parent / (key(request_id + ":send") + ".json")).exists():
                raise ConfigUsageError(
                    f"Parent receipt {request_id} is missing but {request_id}:send still exists. "
                    "Inspect the original task and retained receipt before proceeding."
                )
            record = {"requestId": request_id, "fingerprint": fingerprint, "state": "pending", "started": time.time()}
            record.update(receipt_fields(description))
            if receipt_meta is not None:
                if callable(receipt_meta):
                    receipt_meta = receipt_meta()
                record["deliveryMeta"] = {k: receipt_meta[k] for k in (
                    "v", "threadId", "provider", "mode", "clientUserMessageId", "inputDigest")}
            if bus_only:
                record["storage"] = "bus"
            atomic_json(path, record)

            # The existing CLI and RPC operations are zero-argument closures.
            # Bind the callback to this task only, while its receipt lock is held.
            owner = asyncio.current_task()

            def checkpoint(thread_id, provider):
                if asyncio.current_task() is not owner:
                    raise RuntimeFailure("Creation checkpoint outside the mutation task")
                record.update(threadId=thread_id, provider=provider, phase="created")
                atomic_json(path, record)

            token = self._mutation.set((checkpoint, description.get("attribution") or {}))
            try:
                result = await operation()
            except BaseException as error:
                if bus_only and isinstance(error, InboxUsageError):
                    # Validation happens before append. A rejected payload must not
                    # claim the ID of a retained event whose receipt was removed.
                    path.unlink()
                    raise
                connection_error = protected and isinstance(error, OSError)
                uncertain = connection_error or isinstance(error, (TransportError, asyncio.CancelledError))
                record.update(state="uncertain" if uncertain else "failed",
                              error=type(error).__name__ if receipt_meta is not None else str(error))
                atomic_json(path, record)
                if connection_error:
                    raise TransportError("Native write connection failed") from error
                raise
            finally:
                self._mutation.reset(token)
            # A completed operation may report partial success or blocked=True. Replay it verbatim.
            result = {**result, "requestId": request_id}
            atomic_json(path, {**record, "state": "succeeded", "result": result})
            return result

    async def commit_wait(self, token: str) -> dict:
        root = self._bus_dir if token.strip().startswith("cmt-bus-") else self.runtime.state
        return await self.cursors.apply_commit(root, token)

    async def reply(self, destination, source, turn_id, *, request_id=None):
        result = await self.wait(source, turn_id, timeout=1)
        if result["status"] not in TERMINAL:
            raise RuntimeFailure("Source turn has not reached a terminal state")
        messages = [x.get("text", "") for x in result["turn"].get("items", []) if x.get("type") == "agentMessage"]
        text = f"[Codex task result: provider={source['modelProvider']}, thread={source['id']}, turn={turn_id}, status={result['status']}]\n"+"\n".join(messages)
        receipt = await self.mutate(request_id, {"command": "reply", "destination": destination["id"], "source": source["id"], "turn": turn_id},
            lambda: self.send(destination, text))
        # Confirm the native turn containing the injected message can be read back.
        async with self.connection(destination) as (_, c):
            verified = False
            for _ in range(10):
                turns = await self.turns(c, destination["id"])
                found = next((x for x in turns if x["id"] == receipt["turnId"]), None)
                if found:
                    contents = [part.get("text", "") for item in found.get("items", [])
                        if item.get("type") == "userMessage" for part in item.get("content", [])]
                    verified = text in contents
                if verified:
                    break
                await asyncio.sleep(.1)
        return {**receipt, "sourceStatus": result["status"], "replyVerified": verified,
            "newTurnStarted": receipt["delivery"] == "start" and verified}

    def launch_watcher(self, source, turn_id, destination, request_id, timeout=0):
        job_id = key(request_id+destination["id"])
        path = self.runtime.state/"watches"/(job_id+".json")
        with FileLock(path.with_suffix(".launch.lock")):
            previous = read_json(path)
            if previous and not previous.get("launchFailed"):
                return {"watchId": job_id, "watchState": previous["state"], "watchFile": str(path)}
            job = {"state": "pending", "source": source, "destination": destination,
                "turnId": turn_id, "requestId": request_id+":reply", "timeout": timeout,
                "home": str(self.runtime.home), "stateDir": getattr(self.runtime, "custom_state", None),
                "binary": self.runtime.binary, "appSocket": self.runtime.app_socket}
            atomic_json(path, job)
            kwargs = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
            source_root = Path(__file__).resolve().parents[2]
            env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(source_root/"src"), str(source_root/"runtime-deps")])}
            try:
                with path.with_suffix(".log").open("ab") as log:
                    process = subprocess.Popen([sys.executable, "-m", "harness_mux.cli", "_watch", str(path)],
                        env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs)
            except (OSError, ValueError) as error:
                atomic_json(path, {**job, "state": "failed", "launchFailed": True, "error": str(error)})
                raise
            return {"watchId": job_id, "watchState": "pending", "watchPid": process.pid, "watchFile": str(path)}


async def run_watcher(path: Path):
    async with locked(path.with_suffix(".lock"), timeout=1):
        job = read_json(path)
        if job["state"] == "completed":
            return job
        job.update(state="running", pid=os.getpid())
        atomic_json(path, job)
        try:
            tasks = Tasks(Runtime(job["home"], job["binary"], job["appSocket"], state_dir=job.get("stateDir")))
            result = await tasks.wait(job["source"], job["turnId"], job["timeout"])
            if result["status"] not in TERMINAL:
                job.update(state="waiting" if result["status"] == "waitingForInput" else "failed", result=result)
            else:
                receipt = await tasks.reply(job["destination"], job["source"], job["turnId"], request_id=job["requestId"])
                job.update(state="completed", result=receipt)
        except Exception as error:
            job.update(state="failed", error=str(error))
        atomic_json(path, job)
        return job
