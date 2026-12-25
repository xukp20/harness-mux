"""Read-only unified 4-state request reconciliation (`recover`) and delta-only progress/blocker summary (`digest`)."""
from __future__ import annotations

from contextlib import suppress
import time
from types import SimpleNamespace
from typing import Any

from . import agy_app, snapshot
from .config import CANONICAL_HARNESSES, ConfigUsageError, normalize_harness_name, resolve_state_dir
from .drivers.runner import inspect_session_liveness
from .drivers.store import SessionOverlayStore
from .inbox import CursorStore
from .mail import MailStore
from .state import key, read_json

_BLOCKER_STATUSES = frozenset({"waitingForInput", "permission_denied", "delivery_unknown", "failed", "systemError"})
_BLOCKER_ATTENTION = frozenset({"approval", "needs_input"})


def add_parser(commands) -> None:
    rec = commands.add_parser(
        "recover",
        help="Read-only 4-state reconciliation for a request ID (accepted / delivered / completed / delivery_unknown)",
    )
    rec.add_argument("--request-id", required=True)
    rec.add_argument("--project", help="Optional Antigravity App project name or UUID")
    rec.add_argument("--format", choices=["json", "text"], default="json")

    dig = commands.add_parser(
        "digest",
        help="Read-only batch summary showing only changed progress, blockers, and unread blocking mail",
    )
    dig.add_argument("--consumer", required=True, help="Persistent consumer name for tracking last digest baseline")
    dig.add_argument("--harness", default="all", help="Filter by harness (all [default], codex, claude, pi, agy, dsh, opencode, acp)")
    dig.add_argument("--scope", help="Optional hmux mail scope to include unread mail")
    dig.add_argument("--as", dest="sub_as", help="Reader identity for --scope mail check (or global --as / HMUX_AGENT)")
    dig.add_argument("--all-mail", action="store_true", help="Include all unread mail (default: blocking priority only)")
    dig.add_argument("--no-advance", action="store_true", help="Inspect without updating the consumer digest baseline")
    dig.add_argument("--format", choices=["json", "text"], default="json")


def _next_action(delivery_state: str, harness: str, request_id: str, session_id: str | None) -> str:
    if delivery_state == "completed":
        if session_id and harness != "codex":
            return f"hmux read --harness {harness} --session {session_id} --request-id {request_id}"
        return "Completed; no retry needed."
    if delivery_state == "delivered":
        return "Request was delivered and is still running or awaiting confirmation; wait or inspect the host before retrying."
    if delivery_state == "accepted":
        return "Request was accepted locally but host delivery is not yet confirmed; re-check before retrying."
    if delivery_state == "failed":
        return "Confirmed failure; inspect error before sending a new request."
    return "Delivery state is unknown; inspect the target app/session before sending a new request ID."


def recover_local(args) -> dict[str, Any]:
    """Unified read-only 4-state recovery across driver overlay receipts, AGY App receipts, and Codex receipts."""
    rid = (args.request_id or "").strip()
    if not rid:
        raise ConfigUsageError("--request-id must not be empty")
    resolved = resolve_state_dir(
        home=getattr(args, "home", None),
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=getattr(args, "config_file", None),
        bus_only=False,
    )
    state_dir = resolved["effectiveStateDir"]
    store = SessionOverlayStore(state_dir)

    # 1. Check driver overlay receipt (`drv-<key>.json`)
    drv_receipt = store.read_receipt(rid)
    if isinstance(drv_receipt, dict):
        harness = str(drv_receipt.get("harness") or "")
        sid = drv_receipt.get("sessionId")
        res = drv_receipt.get("result") if isinstance(drv_receipt.get("result"), dict) else {}
        turn_id = res.get("turnId")
        rec_state = str(drv_receipt.get("state") or "pending")
        session = inspect_session_liveness(store, harness, str(sid)) if harness and sid else None

        # For AGY App sessions, correlate with native App receipt + transcript + Stop.
        if harness == "agy" and isinstance(session, dict) and session.get("backend") == "app":
            app_info = agy_app.reconcile_turn(session, request_id=rid)
            dstate = str(app_info.get("deliveryState") or "delivery_unknown")
            status = str(app_info.get("status") or "delivery_unknown")
            out: dict[str, Any] = {
                "requestId": rid,
                "harness": "agy",
                "backend": "app",
                "sessionId": sid,
                "nativeSessionId": app_info.get("conversationId") or session.get("nativeSessionId"),
                "turnId": turn_id,
                "receiptState": rec_state,
                "status": status,
                "deliveryState": dstate,
                "nextAction": _next_action(dstate, "agy", rid, sid),
            }
            for field in ("reply", "truncated", "completionWarning", "fullTranscriptPath", "error", "observedModel",
                          "terminationReason"):
                if field in app_info and app_info[field] is not None:
                    out[field] = app_info[field]
            return out

        # Non-App detached CLI driver
        term_ev = None
        if harness and sid and turn_id:
            events, _, _ = store.read_events(harness, str(sid))
            term_ev = next(
                (
                    e for e in reversed(events)
                    if e.get("turnId") == turn_id
                    and e.get("kind") in {
                        "turn_completed", "turn_failed", "turn_interrupted",
                        "permission_denied", "waiting_for_input", "delivery_unknown",
                    }
                ),
                None,
            )
        if term_ev is not None:
            ev_status = str(term_ev.get("status") or ("completed" if term_ev.get("kind") == "turn_completed" else "failed"))
            dstate = "completed" if ev_status == "completed" else ("delivery_unknown" if ev_status == "delivery_unknown" else "failed")
            out = {
                "requestId": rid,
                "harness": harness,
                "sessionId": sid,
                "nativeSessionId": (session or {}).get("nativeSessionId") or res.get("nativeSessionId"),
                "turnId": turn_id,
                "receiptState": rec_state,
                "status": ev_status,
                "deliveryState": dstate,
                "nextAction": _next_action(dstate, harness, rid, sid),
            }
            if term_ev.get("text"):
                out["reply"] = term_ev["text"]
            if term_ev.get("error"):
                out["error"] = term_ev["error"]
            return out

        if rec_state == "running":
            dstate = "delivered" if res.get("childPid") or res.get("nativeSessionId") else "accepted"
            status = "running"
        elif rec_state == "finished":
            status = str(res.get("status") or "completed")
            dstate = "completed" if status == "completed" else ("delivery_unknown" if status == "delivery_unknown" else "failed")
        elif rec_state == "interrupted":
            status = "interrupted"
            dstate = "failed"
        else:
            status = "delivery_unknown"
            dstate = "delivery_unknown" if rec_state == "delivery_unknown" else "accepted"
        return {
            "requestId": rid,
            "harness": harness,
            "sessionId": sid,
            "nativeSessionId": (session or {}).get("nativeSessionId") or res.get("nativeSessionId"),
            "turnId": turn_id,
            "receiptState": rec_state,
            "status": status,
            "deliveryState": dstate,
            "nextAction": _next_action(dstate, harness, rid, sid),
            **({"error": drv_receipt.get("error")} if drv_receipt.get("error") else {}),
        }

    # 2. Check standalone AGY App sidecar receipts (e.g. `agy-app notify`, `agy-app send`, `agy-app adopt`)
    try:
        app_rec = agy_app.recover_request(rid, project=getattr(args, "project", None))
        dstate = str(app_rec.get("deliveryState") or "delivery_unknown")
        return {
            "requestId": rid,
            "harness": "agy",
            "backend": "app",
            **app_rec,
            "nextAction": _next_action(dstate, "agy", rid, None),
        }
    except ConfigUsageError:
        pass

    # 3. Check Codex receipt (`receipts/<key>.json`)
    codex_receipt = read_json(state_dir / "receipts" / f"{key(rid)}.json")
    if isinstance(codex_receipt, dict):
        cstate = str(codex_receipt.get("state") or "pending")
        res = codex_receipt.get("result") if isinstance(codex_receipt.get("result"), dict) else {}
        if cstate == "succeeded":
            dstate = "delivered" if res.get("turnId") or res.get("queuedSubmissionId") else "accepted"
            status = str(res.get("status") or "accepted")
        elif cstate == "failed":
            dstate = "failed"
            status = "failed"
        else:
            dstate = "delivery_unknown" if cstate == "uncertain" else "accepted"
            status = "delivery_unknown"
        return {
            "requestId": rid,
            "harness": "codex",
            "threadId": res.get("threadId") or (codex_receipt.get("deliveryMeta") or {}).get("threadId"),
            "turnId": res.get("turnId"),
            "receiptState": cstate,
            "status": status,
            "deliveryState": dstate,
            "nextAction": _next_action(dstate, "codex", rid, None),
        }

    raise ConfigUsageError(f"No matching receipt found for request ID '{rid}'. Inspect the target before retrying")


def format_recover_text(data: dict[str, Any]) -> str:
    lines = [
        f"Recover | requestId={data.get('requestId')} | harness={data.get('harness')} "
        f"| deliveryState={data.get('deliveryState')} | status={data.get('status')}",
    ]
    ids = []
    if data.get("sessionId"):
        ids.append(f"session={data['sessionId']}")
    if data.get("nativeSessionId") or data.get("conversationId"):
        ids.append(f"native={data.get('nativeSessionId') or data.get('conversationId')}")
    if data.get("turnId"):
        ids.append(f"turn={data['turnId']}")
    if ids:
        lines.append("Target: " + " | ".join(ids))
    if data.get("truncated"):
        lines.append(f"WARNING: reply truncated ({data.get('completionWarning') or 'full transcript unavailable'})")
    if data.get("error"):
        lines.append(f"Error: {data['error']}")
    if data.get("nextAction"):
        lines.append(f"Next: {data['nextAction']}")
    return "\n".join(lines)


def _session_digest_row(harness: str, rec: dict[str, Any]) -> dict[str, Any]:
    sid = str(rec.get("sessionId") or "")
    status = str(rec.get("status") or "unknown")
    active = rec.get("activeTurnId")
    turn_id = active or rec.get("lastTurnId")
    attention = None
    if status == "waitingForInput":
        attention = "needs_input"
    elif status == "permission_denied":
        attention = "approval"
    app_obs = None
    if harness == "agy" and rec.get("backend") == "app" and not active:
        app_obs = agy_app.observation_summary(rec)
    row = {
        "key": f"{harness}:{sid}",
        "harness": harness,
        "sessionId": sid,
        "nativeSessionId": rec.get("nativeSessionId"),
        "title": rec.get("title"),
        "status": status,
        "turnId": turn_id,
        "attention": attention,
        "lastError": rec.get("lastError"),
        "truncated": bool(rec.get("lastTruncated")),
        "completionWarning": rec.get("lastCompletionWarning"),
    }
    if app_obs and app_obs.get("status") != "unconfirmed":
        row["appObservation"] = app_obs
    return row


def _fingerprint(row: dict[str, Any]) -> dict[str, Any]:
    obs = row.get("appObservation") if isinstance(row.get("appObservation"), dict) else {}
    return {
        "status": row.get("status"),
        "turnId": row.get("turnId"),
        "attention": row.get("attention"),
        "lastError": row.get("lastError"),
        "truncated": bool(row.get("truncated")),
        "appObsStatus": obs.get("status"),
        "appObsContinuation": obs.get("continuation"),
    }


async def run_digest(args, *, actor: str | None = None) -> dict[str, Any]:
    """Collect read-only local sessions (+ optional unread blocking mail) and emit only deltas and blockers."""
    resolved = resolve_state_dir(
        home=getattr(args, "home", None),
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=getattr(args, "config_file", None),
        bus_only=False,
    )
    state_dir = resolved["effectiveStateDir"]
    bus_dir = resolved["effectiveBusDir"]
    node_id = resolved["effectiveNodeId"]
    harness_filter = normalize_harness_name(getattr(args, "harness", "all")) or "all"

    store = SessionOverlayStore(state_dir)
    current_rows: dict[str, dict[str, Any]] = {}
    collected_harnesses: set[str] = set()

    # 1. Non-Codex driver sessions (read-only liveness inspection; never mutates session.json)
    for h in CANONICAL_HARNESSES[1:]:
        if harness_filter not in ("all", h):
            continue
        collected_harnesses.add(h)
        for raw in store.list_sessions(h):
            rec = inspect_session_liveness(store, h, raw["sessionId"])
            if rec is None:
                continue
            row = _session_digest_row(h, rec)
            current_rows[row["key"]] = row

    # 2. Best-effort Codex read-only snapshot (only when Codex requested; never starts a server)
    codex_warnings: list[str] = []
    if harness_filter in ("all", "codex"):
        try:
            snap = await snapshot.handle_rpc(
                "snapshot.get",
                {
                    "harness": "codex",
                    "limit": 200,
                    "home": getattr(args, "home", None),
                    "stateDir": str(state_dir),
                    "busDir": str(bus_dir),
                    "configFile": getattr(args, "config_file", None),
                    "appSocket": getattr(args, "app_socket", None),
                },
            )
            codex_warnings = list(snap.get("warnings") or [])
            if "codex" not in (snap.get("failedSources") or []):
                collected_harnesses.add("codex")
            for item in snap.get("sessions") or []:
                sid = str(item.get("sessionId") or "")
                if not sid:
                    continue
                status = str(item.get("turnStatus") or item.get("nativeStatus") or "unknown")
                row = {
                    "key": f"codex:{sid}",
                    "harness": "codex",
                    "sessionId": sid,
                    "nativeSessionId": item.get("nativeSessionId") or sid,
                    "title": None,
                    "status": status,
                    "turnId": item.get("turnId"),
                    "attention": item.get("attention"),
                    "lastError": None,
                    "truncated": False,
                    "completionWarning": None,
                }
                current_rows[row["key"]] = row
        except Exception:
            codex_warnings.append("codexUnavailable")

    # 3. Compare against persistent consumer digest baseline (preserve harnesses not collected this run)
    cursors = CursorStore(bus_dir, bus_dir, shared_fs=bool(resolved["sharedBus"]), node_id=node_id)
    cursor_data = cursors.load(args.consumer)
    prev_digest = cursor_data.get("digest") if isinstance(cursor_data.get("digest"), dict) else {}
    prev_sessions = prev_digest.get("sessions") if isinstance(prev_digest.get("sessions"), dict) else {}

    changed: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    unchanged = 0
    next_sessions: dict[str, dict[str, Any]] = {
        k: v for k, v in prev_sessions.items()
        if ":" not in k or k.split(":", 1)[0] not in collected_harnesses
    }

    for skey, row in sorted(current_rows.items()):
        fp = _fingerprint(row)
        next_sessions[skey] = fp
        old_fp = prev_sessions.get(skey)
        is_blocker = (
            row.get("attention") in _BLOCKER_ATTENTION
            or row.get("status") in _BLOCKER_STATUSES
            or bool(row.get("completionWarning"))
        )
        if is_blocker:
            blockers.append({
                "harness": row["harness"],
                "sessionId": row["sessionId"],
                "title": row["title"],
                "status": row["status"],
                "attention": row["attention"],
                "turnId": row["turnId"],
                **({"error": row["lastError"]} if row.get("lastError") else {}),
                **({"completionWarning": row["completionWarning"]} if row.get("completionWarning") else {}),
            })
        if old_fp != fp:
            changed.append({
                "harness": row["harness"],
                "sessionId": row["sessionId"],
                "title": row["title"],
                "from": old_fp.get("status") if isinstance(old_fp, dict) else None,
                "to": row["status"],
                "turnId": row["turnId"],
                "attention": row["attention"],
                **({"error": row["lastError"]} if row.get("lastError") else {}),
                **({"truncated": True, "completionWarning": row["completionWarning"]} if row.get("truncated") else {}),
                **({"appObservation": row["appObservation"]} if row.get("appObservation") else {}),
            })
        else:
            unchanged += 1

    # 4. Optional unread mail check (100% read-only: never registers reader or acks mail)
    unread_mail: list[dict[str, Any]] = []
    scope = getattr(args, "scope", None)
    reader = getattr(args, "sub_as", None) or actor
    if scope:
        if not reader:
            raise ConfigUsageError("digest --scope requires --as (or HMUX_AGENT)")
        from .mail import validate_agent, validate_scope

        resolved_scope = validate_scope(scope)
        resolved_reader = validate_agent(reader, "reader")
        mail_store = MailStore(bus_dir, shared_fs=bool(resolved["sharedBus"]))
        messages = mail_store._load_messages(resolved_scope)
        acks = mail_store._ack_index(mail_store._load_acks(resolved_scope))
        want_priority = None if getattr(args, "all_mail", False) else "blocking"
        for msg in messages:
            if not mail_store._addressed_to(msg, resolved_reader):
                continue
            if want_priority is not None and msg.get("priority", "normal") != want_priority:
                continue
            if acks.get(msg["id"], {}).get(resolved_reader) is not None:
                continue
            unread_mail.append({
                "id": msg["id"],
                "from": msg["from"],
                "priority": msg.get("priority", "normal"),
                "subject": msg["subject"],
                "ts": msg.get("ts"),
            })
        unread_mail = unread_mail[-50:]

    advanced = False
    if not getattr(args, "no_advance", False):
        await cursors.update_digest(args.consumer, next_sessions)
        advanced = True

    return {
        "consumer": args.consumer,
        "node": node_id,
        "harness": harness_filter,
        "baselineInitialized": bool(prev_sessions),
        "advanced": advanced,
        "hasUpdates": bool(changed or blockers or unread_mail),
        "changed": changed,
        "blockers": blockers,
        "unreadMail": unread_mail,
        "unchangedCount": unchanged,
        "totalSessions": len(current_rows),
        **({"warnings": codex_warnings} if codex_warnings else {}),
    }


def format_digest_text(data: dict[str, Any]) -> str:
    lines = [
        f"Digest | consumer={data['consumer']} | changed={len(data['changed'])} "
        f"| blockers={len(data['blockers'])} | unreadMail={len(data['unreadMail'])} "
        f"| unchanged={data['unchangedCount']}",
    ]
    if not data.get("hasUpdates"):
        lines.append("(no changes or blockers)")
        return "\n".join(lines)
    if data["blockers"]:
        lines.append("Blockers:")
        for b in data["blockers"]:
            label = b.get("title") or b["sessionId"]
            detail = b.get("attention") or b.get("status")
            err = f" - {b['error']}" if b.get("error") else ""
            lines.append(f"  - [{b['harness']}:{b['sessionId']}] {label}: {detail}{err}")
    if data["changed"]:
        lines.append("Changed:")
        for c in data["changed"]:
            label = c.get("title") or c["sessionId"]
            trans = f"{c['from']} -> {c['to']}" if c.get("from") is not None else f"new ({c['to']})"
            turn = f" ({c['turnId']})" if c.get("turnId") else ""
            lines.append(f"  - [{c['harness']}:{c['sessionId']}] {label}: {trans}{turn}")
    if data["unreadMail"]:
        lines.append("Unread mail:")
        for m in data["unreadMail"]:
            lines.append(f"  - {m['id']} [{m['priority']}] from={m['from']}: {m['subject']}")
    return "\n".join(lines)


async def handle_rpc(op: str, args: dict[str, Any], *, actor: str | None = None) -> dict[str, Any]:
    """Handle remote `recover` and `digest` RPC operations."""
    base_kwargs = {
        "home": args.get("home"),
        "state_dir": args.get("stateDir"),
        "bus_dir": args.get("busDir"),
        "config_file": args.get("configFile"),
        "app_socket": args.get("appSocket"),
    }
    if op == "recover":
        rid = str(args.get("requestId") or "").strip()
        if not rid:
            raise ConfigUsageError("recover requires a non-empty 'requestId'")
        ns = SimpleNamespace(
            request_id=rid,
            project=args.get("project"),
            **base_kwargs,
        )
        res = recover_local(ns)
        resolved = resolve_state_dir(
            home=base_kwargs["home"],
            state_dir=base_kwargs["state_dir"],
            bus_dir=base_kwargs["bus_dir"],
            config_path=base_kwargs["config_file"],
            bus_only=False,
        )
        res["node"] = resolved["effectiveNodeId"]
        return res
    if op == "digest":
        consumer = str(args.get("consumer") or "").strip()
        if not consumer:
            raise ConfigUsageError("digest requires a non-empty 'consumer'")
        ns = SimpleNamespace(
            consumer=consumer,
            harness=args.get("harness") or "all",
            scope=args.get("scope"),
            sub_as=args.get("mailActor"),
            all_mail=bool(args.get("allMail", False)),
            no_advance=bool(args.get("noAdvance", False)),
            **base_kwargs,
        )
        return await run_digest(ns, actor=actor)
    raise ConfigUsageError(f"Unsupported digest RPC op: {op}")
