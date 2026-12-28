"""Opt-in local Antigravity App sidecars. Only App sidecar processes invoke agentapi."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid

from .config import ConfigUsageError, resolve_state_dir
from .state import FileLock, atomic_json, build_hmux_subprocess_argv, key, read_json

_TRUNCATED_MARKER_RE = re.compile(r"<truncated \d+ bytes>")
_SIDECAR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_IDLE_NATIVE_STATES = frozenset({"IDLE", "idle", "COMPLETED", "completed"})


def add_parser(commands):
    app = commands.add_parser("agy-app", help="Local Antigravity App sidecar and diagnostics")
    actions = app.add_subparsers(dest="app_action", required=True)
    actions.add_parser("doctor", help="Check local App project bindings and sidecar locks")
    actions.add_parser("projects", help="List local Antigravity App projects and sidecar attachments")
    setup_p = actions.add_parser("setup", help="Preview App registration. Enable the sidecar in the App")
    setup_p.add_argument("--apply", action="store_true", help="Back up and register the default sidecar and Stop observer")
    attach_p = actions.add_parser("attach", help="Attach a dedicated hmux sidecar to an existing App project")
    attach_p.add_argument("--project", required=True, help="Existing App project name or UUID")
    attach_p.add_argument("--sidecar", help="Optional sidecar ID (defaults to hmux-<project-slug>)")
    attach_p.add_argument("--apply", action="store_true", help="Back up and write sidecar manifest and config binding")
    detach_p = actions.add_parser("detach", help="Detach an attached hmux project sidecar")
    detach_p.add_argument("--project", help="Attached App project name or UUID")
    detach_p.add_argument("--sidecar", help="Sidecar ID to detach")
    detach_p.add_argument("--apply", action="store_true", help="Back up and remove sidecar binding and manifest")
    recover_p = actions.add_parser("recover", help="Read a native request receipt without resending")
    recover_p.add_argument("--request-id", required=True)
    recover_p.add_argument("--project", help="Optional App project name or UUID")
    for name in ("serve", "observe-stop", "create", "send", "notify", "adopt", "status", "read", "wait"):
        p = actions.add_parser(name)
        if name == "serve":
            p.add_argument("--sidecar", default="hmux", help="Sidecar ID serving this App project")
            continue
        if name == "observe-stop":
            continue
        p.add_argument("--project", help="Expected App project name or UUID (auto-detected when unambiguous)")
        if name != "create":
            p.add_argument("--conversation", required=True, type=uuid.UUID)
        if name in ("create", "send", "notify"):
            p.add_argument("--message")
            p.add_argument("--message-file")
            p.add_argument("--request-id", required=True)
        if name in ("create", "send", "adopt"):
            p.add_argument("--model", help="Requested model or tier (App may fall back)")
        if name in ("create", "notify", "adopt"):
            p.add_argument("--title")
        if name == "adopt":
            p.add_argument("--request-id", help="Optional idempotent request ID for adopting this conversation")
            p.add_argument("--tag", dest="tags", action="append", default=[], help="Overlay session tag (repeatable)")
        if name == "send":
            p.add_argument("--after", required=True, help="Request ID of the expected previous turn")
        if name == "wait":
            p.add_argument("--timeout", type=int, default=300)


def _config_home() -> Path:
    return Path.home() / ".gemini" / "config"


def _projects_dir() -> Path:
    return _config_home() / "projects"


def _data(sidecar_id: str = "hmux") -> Path:
    return Path.home() / ".gemini" / "antigravity" / "sidecar_data" / sidecar_id / "data"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _is_hmux_sidecar_manifest(manifest: object) -> bool:
    if not isinstance(manifest, dict) or "builtin" in manifest:
        return False
    args = manifest.get("args")
    if not isinstance(args, list):
        return False
    return "agy-app" in args and "serve" in args


def _sidecar_running(root: Path) -> bool:
    if not (root / "serve.lock").is_file():
        return False
    try:
        with FileLock(root / "serve.lock", timeout=0, create=False):
            return False
    except TimeoutError:
        return True
    except OSError:
        return False


def _read_config_sidecars() -> dict[str, dict]:
    settings = read_json(_config_home() / "config.json", {})
    raw = settings.get("sidecars", {}) if isinstance(settings, dict) else {}
    return raw if isinstance(raw, dict) else {}


def list_hmux_sidecars() -> list[dict]:
    """Discover all configured hmux App sidecars (default 'hmux' plus attached project sidecars)."""
    cfg_sidecars = _read_config_sidecars()
    manifests_root = _config_home() / "sidecars"
    discovered: list[str] = []
    if "hmux" in cfg_sidecars or (manifests_root / "hmux" / "sidecar.json").is_file():
        discovered.append("hmux")
    if manifests_root.is_dir():
        for entry in sorted(manifests_root.iterdir()):
            if not entry.is_dir() or entry.name == "hmux":
                continue
            manifest = read_json(entry / "sidecar.json", {})
            if _is_hmux_sidecar_manifest(manifest):
                discovered.append(entry.name)
    for sid in sorted(cfg_sidecars):
        if sid not in discovered and (sid == "hmux" or sid.startswith("hmux-")):
            mpath = manifests_root / sid / "sidecar.json"
            if mpath.is_file() and not _is_hmux_sidecar_manifest(read_json(mpath, {})):
                continue
            discovered.append(sid)

    project_names = {row["projectId"]: row["name"] for row in _read_project_files()}
    out: list[dict] = []
    for sid in discovered:
        entry = cfg_sidecars.get(sid)
        entry = entry if isinstance(entry, dict) else {}
        pid = entry.get("projectId")
        pid = pid.strip() if isinstance(pid, str) and pid.strip() else None
        enabled = entry.get("enabled") is True and pid is not None
        root = _data(sid)
        out.append({
            "sidecarId": sid,
            "projectId": pid,
            "projectName": project_names.get(pid) if pid else None,
            "enabled": enabled,
            "running": _sidecar_running(root),
            "dataDirectory": str(root),
        })
    return out


def _read_project_files() -> list[dict]:
    pdir = _projects_dir()
    if not pdir.is_dir():
        return []
    rows: list[dict] = []
    for path in sorted(pdir.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        data = read_json(path)
        if not isinstance(data, dict):
            continue
        pid = data.get("id")
        if not isinstance(pid, str) or not pid.strip():
            continue
        res = data.get("projectResources", {})
        items = res.get("resources", []) if isinstance(res, dict) else []
        folders = [
            str(it.get("folderUri"))
            for it in items
            if isinstance(it, dict) and isinstance(it.get("folderUri"), str)
        ]
        sidecar = data.get("sidecar")
        owner_sidecar = sidecar.get("sidecarId") if isinstance(sidecar, dict) else None
        rows.append({
            "projectId": pid.strip(),
            "name": str(data.get("name") or pid.strip()),
            "folders": folders,
            "sidecarId": owner_sidecar,
            "isSidecarProject": bool(owner_sidecar),
        })
    return rows


def list_projects() -> list[dict]:
    """List local Antigravity projects annotated with any attached hmux sidecar."""
    sidecars = list_hmux_sidecars()
    by_project = {s["projectId"]: s for s in sidecars if s.get("enabled") and s.get("projectId")}
    out: list[dict] = []
    for row in _read_project_files():
        bound = by_project.get(row["projectId"])
        out.append({
            **row,
            "hmuxSidecar": bound["sidecarId"] if bound else None,
            "hmuxSidecarRunning": bool(bound["running"]) if bound else False,
        })
    return out


def resolve_project_ref(ref: str, *, require_file: bool = False) -> dict:
    """Resolve an App project by UUID or display name."""
    cleaned = (ref or "").strip()
    if not cleaned:
        raise ConfigUsageError("Project reference must not be empty")
    files = _read_project_files()
    for row in files:
        if row["projectId"] == cleaned:
            return row
    exact_name = [row for row in files if row["name"] == cleaned]
    if len(exact_name) == 1:
        return exact_name[0]
    if len(exact_name) > 1:
        ids = ", ".join(r["projectId"] for r in exact_name)
        raise ConfigUsageError(f"Ambiguous project name '{cleaned}'; pass a project UUID ({ids})")
    ci_name = [row for row in files if row["name"].lower() == cleaned.lower()]
    if len(ci_name) == 1:
        return ci_name[0]
    if len(ci_name) > 1:
        ids = ", ".join(r["projectId"] for r in ci_name)
        raise ConfigUsageError(f"Ambiguous project name '{cleaned}'; pass a project UUID ({ids})")
    if not require_file:
        for sc in list_hmux_sidecars():
            if sc.get("projectId") == cleaned:
                return {"projectId": cleaned, "name": cleaned, "folders": [], "sidecarId": sc["sidecarId"],
                        "isSidecarProject": True}
        return {"projectId": cleaned, "name": cleaned, "folders": [], "sidecarId": None, "isSidecarProject": False}
    raise ConfigUsageError(f"Unknown Antigravity project '{cleaned}'. Run hmux agy-app projects")


def data_dir_for_project(project: str, *, allow_default_fallback: bool = False) -> tuple[str, Path]:
    """Map an App project ID to its attached hmux sidecar ID and data directory."""
    sidecars = list_hmux_sidecars()
    for sc in sidecars:
        if sc["enabled"] and sc["projectId"] == project:
            return sc["sidecarId"], Path(sc["dataDirectory"])
    if allow_default_fallback and not (_config_home() / "config.json").is_file():
        return "hmux", _data("hmux")
    raise ConfigUsageError(
        f"No enabled hmux App sidecar bound to project '{project}'. Run hmux agy-app projects or hmux agy-app attach"
    )


def _all_data_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path):
        resolved = p.resolve() if p.exists() else p
        if resolved not in seen:
            seen.add(resolved)
            roots.append(p)

    _add(_data("hmux"))
    for sc in list_hmux_sidecars():
        _add(Path(sc["dataDirectory"]))
    base = Path.home() / ".gemini" / "antigravity" / "sidecar_data"
    if base.is_dir():
        for entry in sorted(base.iterdir()):
            if entry.is_dir() and (entry.name == "hmux" or entry.name.startswith("hmux-")):
                d = entry / "data"
                if d.is_dir():
                    _add(d)
    return roots


def _find_session_root(cid: str, project: str | None = None) -> tuple[Path, dict] | None:
    for root in _all_data_roots():
        record = read_json(root / (cid + ".json"))
        if isinstance(record, dict) and record.get("conversationId") == cid:
            if project is None or record.get("project") == project:
                return root, record
    return None


def _api(*argv):
    # The App puts its own executable on the sidecar PATH. Never fall back to agy.
    binary = shutil.which("agentapi")
    if not binary or "antigravity-cli" in Path(binary).resolve().parts:
        raise ValueError("App agentapi missing from the sidecar PATH")
    try:
        result = subprocess.run([binary, *argv], stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=15, check=False)
        obj = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise ValueError("agentapi unavailable or response unreadable") from None
    if result.returncode or not isinstance(obj, dict) or obj.get("error"):
        raise ValueError("agentapi rejected the call or could not reach the App")
    body = obj.get("response", obj)
    # The App returns a command-specific envelope inside response.
    envelope = {"new-conversation": "newConversation", "send-message": "sendMessage",
                "get-conversation-metadata": "conversationMetadata"}[argv[0]]
    if isinstance(body, dict) and not body.get("error"):
        body = body.get(envelope, body)
    if not isinstance(body, dict) or body.get("error") or body.get("success") is False:
        raise ValueError("Unexpected agentapi response")
    return body


def _native_id(body):
    return body.get("conversationId") or body.get("conversation_id") or body.get("recipientId")


def _session(root, cid, project):
    record = read_json(root / (cid + ".json"))
    if not record or record["project"] != project:
        raise ConfigUsageError("No hmux App conversation in this project")
    return record


def _transcript(cid):
    return Path.home() / ".gemini" / "antigravity" / "brain" / cid / ".system_generated/logs/transcript.jsonl"


def _input_hash(content):
    if content.startswith("<USER_REQUEST>\n"):
        content = content.split("\n</USER_REQUEST>", 1)[0].removeprefix("<USER_REQUEST>\n")
    return _digest(content.strip())


def _final_answer(step):
    return (step.get("type") == "PLANNER_RESPONSE" and step.get("status") == "DONE"
            and not step.get("tool_calls") and isinstance(step.get("content"), str)
            and bool(step["content"].strip()))


def _is_truncated_step(step: dict) -> bool:
    tfields = step.get("truncated_fields")
    if isinstance(tfields, list) and "content" in tfields:
        return True
    content = step.get("content")
    return isinstance(content, str) and bool(_TRUNCATED_MARKER_RE.search(content))


def _read_full_step_content(cid: str, line_index: int, compact_step: dict) -> tuple[str | None, bool]:
    """Recover untruncated final reply from line-aligned transcript_full.jsonl."""
    full_path = _transcript(cid).with_name("transcript_full.jsonl")
    if line_index < 0 or not full_path.is_file():
        return None, False
    try:
        target_line = None
        with full_path.open("r", encoding="utf-8") as stream:
            for idx, line in enumerate(stream):
                if idx == line_index:
                    target_line = line
                    break
        if target_line is None:
            return None, False
        full_step = json.loads(target_line)
    except (OSError, ValueError):
        return None, False
    if not isinstance(full_step, dict) or full_step.get("type") != "PLANNER_RESPONSE":
        return None, False
    full_content = full_step.get("content")
    if not isinstance(full_content, str) or not full_content.strip():
        return None, False
    if _is_truncated_step(full_step):
        return None, False
    compact_content = compact_step.get("content") or ""
    marker = _TRUNCATED_MARKER_RE.search(compact_content)
    if marker:
        prefix = compact_content[:marker.start()].rstrip("\n")
        suffix = compact_content[marker.end():].lstrip("\n")
        if prefix and not full_content.startswith(prefix[:min(len(prefix), 64)]):
            return None, False
        if suffix and not full_content.endswith(suffix[-min(len(suffix), 64):]):
            return None, False
    return full_content, True


_INPUT_CUT = re.compile(r"\n<truncated ([0-9]+) bytes>\n")


def _history(data: bytes, cid: str | None):
    """Read the compact log, resolving only clipped user messages in one pass."""
    full = None
    next_line = 0
    try:
        for idx, line in enumerate(data.splitlines()):
            if not line.strip():
                continue
            step = json.loads(line)
            if not isinstance(step, dict):
                raise ValueError("Invalid App transcript row")
            if step.get("type") != "USER_INPUT":
                yield idx, step
                continue
            compact = step.get("content")
            if not isinstance(compact, str):
                raise ValueError("Missing App input content")
            flagged = "content" in (step.get("truncated_fields") or [])
            if flagged or _INPUT_CUT.search(compact):
                if not cid or str(uuid.UUID(cid)) != cid:
                    raise ValueError("Missing or invalid App conversation for long input")
                if full is None:
                    full = _transcript(cid).with_name("transcript_full.jsonl").open("rb")
                while next_line <= idx:
                    raw = full.readline()
                    if not raw:
                        raise ValueError("Incomplete App input history")
                    next_line += 1
                original = json.loads(raw)
                if not isinstance(original, dict) or any(
                    original.get(k) != step.get(k)
                    for k in ("type", "step_index", "created_at", "source", "status")
                ):
                    raise ValueError("App input steps disagree")
                text = original.get("content")
                if not isinstance(text, str) or "content" in (original.get("truncated_fields") or []):
                    raise ValueError("Incomplete App input")
                # A user can also type a literal marker. Only replace an actual cut.
                if compact != text or flagged:
                    for marker in _INPUT_CUT.finditer(compact):
                        left, right = compact[:marker.start()], compact[marker.end():]
                        if (text.startswith(left) and text.endswith(right)
                                and len(text.encode()) == len(left.encode()) + int(marker[1]) + len(right.encode())):
                            break
                    else:
                        raise ValueError("App input truncation does not match full log")
                step["content"] = text
            yield idx, step
    finally:
        if full is not None:
            full.close()


def _snapshot_reply_with_index(data, record):
    """Only a final answer at the end of the exact sequence of owned inputs qualifies."""
    inputs = []
    last = {}
    last_idx = -1
    previous_answer = False
    for idx, step in _history(data, record.get("conversationId")):
        previous_answer = previous_answer or _final_answer(last)
        last = step
        last_idx = idx
        if last["type"] == "USER_INPUT":
            inputs.append(_input_hash(last["content"]))
            previous_answer = False
    if inputs != record["inputs"][:len(inputs)]:
        return "diverged", None, -1
    if inputs != record["inputs"]:
        return "pending", None, -1
    return ("continuation" if previous_answer else "aligned"), (last if _final_answer(last) else None), last_idx


def _snapshot_reply(data, record):
    state, answer, _ = _snapshot_reply_with_index(data, record)
    return state, answer


def _extract_inputs(data: bytes, cid: str | None = None) -> tuple[list[str], dict | None]:
    inputs: list[str] = []
    last: dict | None = None
    for _, step in _history(data, cid):
        last = step
        if step.get("type") == "USER_INPUT" and isinstance(step.get("content"), str):
            inputs.append(_input_hash(step["content"]))
    return inputs, last


def _observe(root, cid, record, *, foreground=False):
    """The submitted turn owns its first Stop. Sending requires the latest Stop."""
    out = {"conversationId": cid, "project": record["project"], "status": "pending",
           "requestedModel": record.get("requestedModel"), "requestId": record["requestId"]}
    if record.get("conversationId", cid) != cid:
        return {**out, "status": "failed", "deliveryState": "failed", "error": "App conversation mismatch"}
    if record.get("uncertain"):
        return {**out, "status": "delivery_unknown", "deliveryState": "delivery_unknown",
                "error": "Check the App before continuing"}
    stop = read_json(root / (cid + ".stop"), {})
    if stop.get("requestId") != record["requestId"]:
        stop = {}
    if foreground and "foreground" in stop:
        stop = stop["foreground"]
    try:
        with _transcript(cid).open("rb") as stream:
            data = stream.read(stop["size"] if foreground and stop else -1)
        state, answer, answer_idx = _snapshot_reply_with_index(data, record)
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
        return out
    if state == "diverged":
        return {**out, "status": "failed", "deliveryState": "failed", "error": "App input history diverged"}
    if state == "pending" or not stop or stop["size"] != len(data):
        return out
    # v1.1.0 only stored size and only accepted fully idle Stops.
    if "sha256" in stop and stop["sha256"] != hashlib.sha256(data).hexdigest():
        return out
    if not foreground and _transcript(cid).stat().st_size != len(data):
        return out
    out.update(terminationReason=stop["reason"], fullyIdle=stop.get("fullyIdle", True),
               continuation=state == "continuation")
    if stop["reason"] != "NO_TOOL_CALL":
        out["status"] = "failed"
    elif answer:
        reply_text = answer["content"]
        if _is_truncated_step(answer):
            full_text, recovered = _read_full_step_content(cid, answer_idx, answer)
            if recovered and full_text is not None:
                reply_text = full_text
            else:
                out["truncated"] = True
                out["completionWarning"] = (
                    "App reply was truncated in transcript.jsonl and full transcript could not be recovered"
                )
                out["fullTranscriptPath"] = str(_transcript(cid).with_name("transcript_full.jsonl"))
        out.update(status="completed", reply=reply_text, observedModel=answer.get("model"))
    elif stop.get("adopted"):
        out.update(status="completed", adopted=True)
    return out


def observation_summary(session):
    """Expose current native evidence without session bindings or message text."""
    unknown = {"status": "unconfirmed"}
    try:
        cid = str(uuid.UUID(session["nativeSessionId"]))
        project = session["appProject"]
        found = _find_session_root(cid, project)
        if found is None:
            _, root = data_dir_for_project(project, allow_default_fallback=True)
            record = _session(root, cid, project)
        else:
            root, record = found
        if record["requestId"] != session.get("appRequest"):
            return unknown
        result = _observe(root, cid, record)
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return unknown
    return {k: result[k] for k in (
        "status", "fullyIdle", "continuation", "terminationReason", "truncated", "completionWarning", "error"
    ) if k in result}


def reconcile_turn(session: dict, request_id: str | None = None) -> dict:
    """Read-only reconciliation for a detached App turn (e.g., after runner exit or restart)."""
    rid = request_id or session.get("activeRequestId") or session.get("appRequest")
    project = session.get("appProject")
    cid = session.get("nativeSessionId")

    root: Path | None = None
    if project:
        try:
            _, root = data_dir_for_project(project, allow_default_fallback=True)
        except ConfigUsageError:
            root = None
    receipt: dict = {}
    if rid:
        candidates = ([root] if root else []) + [r for r in _all_data_roots() if r != root]
        for cand in candidates:
            found_r = read_json(cand / ("request-" + key(rid) + ".json"), {})
            if isinstance(found_r, dict) and isinstance(found_r.get("result"), dict):
                receipt = found_r
                root = cand
                break

    ack = receipt.get("result", {}) if isinstance(receipt, dict) else {}
    if not cid and ack.get("conversationId"):
        cid = ack.get("conversationId")
    if not project and ack.get("project"):
        project = ack.get("project")

    if not ack:
        return {
            "status": "delivery_unknown",
            "deliveryState": "accepted" if rid else "delivery_unknown",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
            "error": "No native App receipt recorded; runner exited before App acknowledgement",
            "recoveryHint": f"hmux recover --request-id {rid}" if rid else "Inspect the App before retrying",
        }
    if ack.get("status") == "delivery_unknown":
        return {
            "status": "delivery_unknown",
            "deliveryState": "delivery_unknown",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
            "error": ack.get("error") or "App delivery state is unknown",
            "recoveryHint": f"hmux recover --request-id {rid}" if rid else "Inspect the App before retrying",
        }
    if ack.get("status") == "failed":
        return {
            "status": "failed",
            "deliveryState": "failed",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
            "error": ack.get("error") or "App rejected the request",
        }
    if ack.get("status") == "delivered":
        return {
            "status": "delivered",
            "deliveryState": "delivered",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
            "kind": ack.get("kind", "agent_notification"),
        }
    if ack.get("status") == "adopted":
        return {
            "status": "completed",
            "deliveryState": "completed",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
            "adopted": True,
        }
    if ack.get("status") != "accepted" or not cid or root is None:
        return {
            "status": "delivery_unknown",
            "deliveryState": "delivery_unknown",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
            "error": "Unexpected native receipt state",
        }
    record = read_json(root / (cid + ".json"))
    if not isinstance(record, dict):
        return {
            "status": "delivery_unknown",
            "deliveryState": "delivered",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
            "error": "Native App session record missing after delivery",
        }
    if record.get("requestId") != rid:
        return {
            "status": "superseded",
            "deliveryState": "completed",
            "requestId": rid,
            "conversationId": cid,
            "project": project,
        }
    obs = _observe(root, cid, record, foreground=True)
    obs_status = obs.get("status")
    if obs_status == "completed":
        return {**obs, "deliveryState": "completed"}
    if obs_status == "failed":
        return {**obs, "deliveryState": "failed"}
    if obs_status == "delivery_unknown":
        return {**obs, "deliveryState": "delivery_unknown"}
    # Still pending in App (delivered, awaiting Stop or Stop lost across restart)
    return {
        **obs,
        "status": "pending",
        "deliveryState": "delivered",
        "recoveryHint": f"hmux recover --request-id {rid}" if rid else "Inspect the App",
    }


def _stop(root, event):
    if (event.get("hookEventName") != "Stop" or type(event.get("fullyIdle")) is not bool
            or event.get("continuationActive")):
        return
    cid = str(uuid.UUID(event["conversationId"]))
    # App hooks may identify the full log. Anchor byte offsets against transcript.jsonl.
    transcript = _transcript(cid)
    if Path(event["transcriptPath"]).expanduser() not in (transcript, transcript.with_name("transcript_full.jsonl")):
        return
    record = read_json(root / (cid + ".json"))
    if (not record or record.get("conversationId", cid) != cid or record.get("uncertain")
            or not record.get("inputs")
            or _input_hash(event["lastUserInput"]) != record["inputs"][-1]):
        return
    data = transcript.read_bytes()
    try:
        state, answer = _snapshot_reply(data, record)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return
    reason = "ERROR" if event.get("error") else event["terminationReason"]
    if state not in ("aligned", "continuation") or (reason == "NO_TOOL_CALL" and not answer):
        return
    # Native async completions can append SYSTEM_MESSAGE and a second reply before
    # the detached worker wakes up. Keep the first boundary without storing text.
    path = root / (cid + ".stop")
    previous = read_json(path, {})
    stop = {"requestId": record["requestId"], "reason": reason, "fullyIdle": event["fullyIdle"],
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    if previous.get("requestId") == record["requestId"]:
        if previous["size"] > len(data) or previous["reason"] != "NO_TOOL_CALL":
            return
        if previous["size"] == len(data) and reason == "NO_TOOL_CALL":
            return
        if "sha256" in previous and hashlib.sha256(data[:previous["size"]]).hexdigest() != previous["sha256"]:
            return
        stop["foreground"] = previous.get("foreground", previous)
    elif state == "continuation":
        # A late wake must not stand in for a missing foreground Stop.
        return
    atomic_json(path, stop)


def _stop_all(event):
    cid = str(uuid.UUID(event["conversationId"]))
    found = _find_session_root(cid)
    if found is not None:
        _stop(found[0], event)
        return
    _stop(_data("hmux"), event)


def _metadata(cid, project):
    body = _api("get-conversation-metadata", cid)
    meta = body.get("metadata", body)
    if not isinstance(meta, dict) or not meta:
        raise ValueError("Missing conversation metadata")
    if _native_id(meta) not in (None, cid) or (meta.get("projectId") or meta.get("project_id")) not in (None, project):
        raise ValueError("App metadata disagrees with the conversation or project")
    return meta.get("status") or meta.get("state")


def _dispatch(root, project, req):
    if req["project"] != project:
        raise ConfigUsageError("Project does not match the active App sidecar")
    cid = str(uuid.UUID(req["conversationId"])) if req.get("conversationId") else None
    action = req["action"]
    if action == "status":
        record = _session(root, cid, project)
        status = _metadata(cid, project)
        out = _observe(root, cid, record)
        out.pop("reply", None)
        return {**out, "nativeStatus": status}
    if action == "probe":
        if not cid:
            raise ConfigUsageError("Probe requires conversationId")
        status = _metadata(cid, project)
        return {"status": "ok", "conversationId": cid, "project": project, "nativeStatus": status}
    if action == "notify":
        if not cid:
            raise ConfigUsageError("Notify requires conversationId")
        rid = req["requestId"]
        receipt = root / ("request-" + key(rid) + ".json")
        fingerprint = _digest(json.dumps(req, sort_keys=True))
        old = read_json(receipt)
        if old:
            if old["fingerprint"] != fingerprint:
                raise ConfigUsageError("Request ID reused with different input")
            return old["result"]
        # Verify target conversation belongs to this project; never require managed history or Stop.
        _metadata(cid, project)
        argv = ["send-message"]
        if req.get("title"):
            argv.append("--title=" + req["title"])
        argv.extend(["--", cid, req["message"]])
        unknown = {"status": "delivery_unknown", "deliveryState": "delivery_unknown",
                   "requestId": rid, "conversationId": cid, "project": project,
                   "recoveryHint": "Inspect the App before retrying"}
        atomic_json(receipt, {"fingerprint": fingerprint, "result": unknown})
        try:
            response = _api(*argv)
            if (response.get("projectId") or response.get("project_id")) not in (None, project):
                return unknown
            if _native_id(response) not in (None, cid):
                return unknown
        except (ValueError, OSError):
            return unknown
        out = {"status": "delivered", "deliveryState": "delivered", "kind": "agent_notification",
               "conversationId": cid, "project": project, "requestId": rid}
        atomic_json(receipt, {"fingerprint": fingerprint, "result": out})
        return out
    if action == "adopt":
        if not cid:
            raise ConfigUsageError("Adopt requires conversationId")
        rid = req["requestId"]
        receipt = root / ("request-" + key(rid) + ".json")
        fingerprint = _digest(json.dumps(req, sort_keys=True))
        old = read_json(receipt)
        if old:
            if old["fingerprint"] != fingerprint:
                raise ConfigUsageError("Request ID reused with different input")
            return old["result"]
        status = _metadata(cid, project)
        if status is not None and status not in _IDLE_NATIVE_STATES:
            raise ValueError("App conversation is busy; wait until idle before adopting")
        existing = read_json(root / (cid + ".json"))
        if existing and existing.get("project") == project:
            out = {"status": "adopted", "deliveryState": "completed", "alreadyManaged": True,
                   "conversationId": cid, "project": project, "requestId": existing["requestId"],
                   "inputCount": len(existing.get("inputs") or [])}
            atomic_json(receipt, {"fingerprint": fingerprint, "result": out})
            return out
        transcript = _transcript(cid)
        if not transcript.is_file():
            raise ValueError("Cannot adopt conversation without local transcript.jsonl")
        data = transcript.read_bytes()
        inputs, _ = _extract_inputs(data, cid)
        record = {"status": "accepted", "conversationId": cid, "project": project,
                  "requestId": rid, "requestedModel": req.get("model"),
                  "inputs": inputs, "adopted": True}
        stop = {"requestId": rid, "reason": "NO_TOOL_CALL", "fullyIdle": True,
                "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "adopted": True}
        atomic_json(root / (cid + ".json"), record)
        atomic_json(root / (cid + ".stop"), stop)
        out = {"status": "adopted", "deliveryState": "completed", "alreadyManaged": False,
               "conversationId": cid, "project": project, "requestId": rid,
               "inputCount": len(inputs)}
        atomic_json(receipt, {"fingerprint": fingerprint, "result": out})
        return out
    if action not in ("create", "send") or bool(cid) != (action == "send"):
        raise ConfigUsageError("Invalid App operation")
    rid = req["requestId"]
    receipt = root / ("request-" + key(rid) + ".json")
    fingerprint = _digest(json.dumps(req, sort_keys=True))
    old = read_json(receipt)
    if old:
        if old["fingerprint"] != fingerprint:
            raise ConfigUsageError("Request ID reused with different input")
        return old["result"]
    inputs = []
    if cid:
        record = _session(root, cid, project)
        if req.get("after") != record["requestId"]:
            raise ValueError("Previous request ID changed")
        status = _metadata(cid, project)
        if status is not None and status not in _IDLE_NATIVE_STATES:
            raise ValueError("App is busy or its state is unknown")
        observed = _observe(root, cid, record)
        if observed["status"] != "completed":
            detail = observed.get("error") or observed.get("terminationReason") or "awaiting current Stop"
            raise ValueError(f"Previous App turn unconfirmed or changed: {detail}")
        inputs = record["inputs"]
        argv = ["send-message", "--as-user"]
    else:
        argv = ["new-conversation"]
        if req.get("title"):
            argv.append("--title=" + req["title"])
    if req.get("model"):
        argv.append("--model=" + req["model"])
    argv.extend(["--", *([cid] if cid else []), req["message"]])
    # Persist before dispatch. Never automatically repeat an ambiguous write.
    unknown = {"status": "delivery_unknown", "requestId": rid, "recoveryHint": "Inspect the App before retrying"}
    atomic_json(receipt, {"fingerprint": fingerprint, "result": unknown})
    if cid:
        atomic_json(root / (cid + ".json"), {**record, "uncertain": True})
    try:
        response = _api(*argv)
        if (response.get("projectId") or response.get("project_id")) not in (None, project):
            return unknown
        if not cid:
            cid = str(uuid.UUID(str(_native_id(response))))
            if (root / (cid + ".json")).exists():
                return unknown
        elif _native_id(response) != cid:
            return unknown
    except (ValueError, OSError):
        return unknown
    out = {"status": "accepted", "conversationId": cid, "project": project,
           "requestId": rid, "requestedModel": req.get("model")}
    atomic_json(root / (cid + ".json"), {**out, "inputs": inputs + [_digest(req["message"].strip())]})
    atomic_json(receipt, {"fingerprint": fingerprint, "result": out})
    return out


def _serve(root, sidecar_id: str = "hmux"):
    data = os.getenv("ANTIGRAVITY_EXECUTABLE_DATA_DIR")
    project = os.getenv("ANTIGRAVITY_PROJECT_ID")
    if not data or Path(data).resolve() != root.resolve() or not project:
        raise ConfigUsageError(f"Launch from the App sidecar named {sidecar_id} with projectId configured")
    with FileLock(root / "serve.lock", timeout=0):
        while True:
            try:
                (root / "in.json").replace(root / "active.json")
            except FileNotFoundError:
                time.sleep(0.25)
                continue
            packet = read_json(root / "active.json")
            (root / "active.json").unlink()
            if packet["expires"] < time.time():
                continue
            try:
                result = _dispatch(root, project, packet["request"])
            except (OSError, ValueError, KeyError, TypeError) as error:
                result = {"status": "failed", "error": str(error)}
            atomic_json(root / "out.json", {"nonce": packet["nonce"], "result": result})


def _exchange(root, req, *, timeout: float = 37.0, lock_timeout: float = 30.0):
    if not root.is_dir():
        raise ConfigUsageError("Enable the hmux App sidecar first")
    with FileLock(root / "client.lock", timeout=lock_timeout):
        nonce = uuid.uuid4().hex
        path = root / "in.json"
        atomic_json(path, {"nonce": nonce, "request": req, "expires": time.time() + min(5.0, max(1.0, timeout))})
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                response = read_json(root / "out.json")
                if response and response["nonce"] == nonce:
                    return response["result"]
                time.sleep(0.1)
        finally:
            path.unlink(missing_ok=True)
        if req["action"] in ("status", "probe"):
            return {"status": "timeout"}
        return {"status": "delivery_unknown", "recoveryHint": "Check sidecar and reuse the same request ID"}


def _resolve_target_project_and_root(
    preferred_project: str | None,
    cid: str | None,
    *,
    probe_running_sidecars: bool = False,
) -> tuple[str, Path]:
    if preferred_project:
        resolved = resolve_project_ref(preferred_project)
        pid = resolved["projectId"]
        _, root = data_dir_for_project(pid, allow_default_fallback=True)
        return pid, root
    if cid:
        found = _find_session_root(cid)
        if found is not None:
            return found[1]["project"], found[0]
        if probe_running_sidecars:
            running = [sc for sc in list_hmux_sidecars() if sc["enabled"] and sc["running"] and sc["projectId"]]
            matches: list[tuple[str, Path]] = []
            for sc in running:
                root = Path(sc["dataDirectory"])
                try:
                    res = _exchange(
                        root,
                        {"action": "probe", "project": sc["projectId"], "conversationId": cid},
                        timeout=3.0,
                        lock_timeout=2.0,
                    )
                except (TimeoutError, OSError, ConfigUsageError):
                    continue
                if res.get("status") == "ok":
                    matches.append((sc["projectId"], root))
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ConfigUsageError("Conversation matched multiple attached App projects; pass --project explicitly")
    pid = project_id()
    _, root = data_dir_for_project(pid, allow_default_fallback=True)
    return pid, root


def _adopt_store(args):
    from .drivers.store import SessionOverlayStore

    resolved_cfg = resolve_state_dir(
        home=getattr(args, "home", None),
        state_dir=getattr(args, "state_dir", None),
        bus_dir=getattr(args, "bus_dir", None),
        config_path=getattr(args, "config_file", None),
        bus_only=False,
    )
    return SessionOverlayStore(resolved_cfg["effectiveStateDir"])


def _adopt_lock_path(store, cid: str) -> Path:
    return store.state_dir / "locks" / f"agy-adopt-{key(cid)}.lock"


def _check_adoptable_overlay(store, cid: str, proj: str) -> dict | None:
    from .drivers.base import ACTIVE_SESSION_STATUSES
    from .drivers.runner import inspect_session_liveness

    matches = [s for s in store.list_sessions("agy") if s.get("nativeSessionId") == cid]
    if len(matches) > 1:
        raise ConfigUsageError(
            f"Multiple hmux overlays already reference Antigravity conversation '{cid}'. Inspect `hmux list --harness agy`."
        )
    existing = inspect_session_liveness(store, "agy", matches[0]["sessionId"]) if matches else None
    if existing is None:
        return None
    if existing.get("backend") != "app" or existing.get("ephemeral"):
        raise ConfigUsageError(
            f"Existing hmux session '{existing['sessionId']}' for '{cid}' is not a persistent App session."
        )
    if existing.get("status") in ACTIVE_SESSION_STATUSES:
        raise ConfigUsageError(
            f"Existing hmux session '{existing['sessionId']}' is currently busy; wait for it to finish before adopting."
        )
    if existing.get("appProject") and existing["appProject"] != proj:
        raise ConfigUsageError(
            f"Existing hmux session '{existing['sessionId']}' belongs to a different App project ({existing['appProject']})."
        )
    return existing


def _ensure_adopted_overlay(args, adopt_result: dict, *, store=None) -> dict:
    cid = adopt_result["conversationId"]
    proj = adopt_result["project"]
    rid = adopt_result["requestId"]
    if store is None:
        store = _adopt_store(args)
        with FileLock(_adopt_lock_path(store, cid), timeout=15):
            return _ensure_adopted_overlay(args, adopt_result, store=store)

    _, sidecar_root = data_dir_for_project(proj, allow_default_fallback=True)
    live_record = read_json(sidecar_root / (cid + ".json"), {})
    live_rid = live_record.get("requestId") if isinstance(live_record, dict) and live_record.get("requestId") else rid
    existing = _check_adoptable_overlay(store, cid, proj)
    if existing is not None:
        patch = {"backend": "app", "appProject": proj, "nativeStorageRoot": str(sidecar_root)}
        if not existing.get("appRequest") or not adopt_result.get("alreadyManaged"):
            patch["appRequest"] = live_rid
        if getattr(args, "title", None):
            patch["title"] = args.title
        store.update_session("agy", existing["sessionId"], patch)
        return {**adopt_result, "sessionId": existing["sessionId"], "overlayReused": True}
    tags = list(getattr(args, "tags", None) or [])
    org = {"origin": "hmux", "tags": tags, "rawTitle": getattr(args, "title", None), "clientIds": [], "lastSentAt": None}
    sess = store.create_session(
        "agy",
        native_session_id=cid,
        native_storage_root=str(sidecar_root),
        title=getattr(args, "title", None) or f"Adopted {cid[:8]}",
        model=getattr(args, "model", None),
        extra={
            "backend": "app",
            "appProject": proj,
            "appRequest": rid,
            "status": "completed",
            "nativeSessionIdSource": "native",
            "organization": org,
        },
    )
    return {**adopt_result, "sessionId": sess["sessionId"], "overlayReused": False}


def recover_request(request_id: str, *, project: str | None = None) -> dict:
    """Read-only native receipt recovery across default and attached hmux sidecars."""
    roots: list[Path] = []
    if project:
        pid = resolve_project_ref(project)["projectId"]
        _, r = data_dir_for_project(pid, allow_default_fallback=True)
        roots.append(r)
    else:
        roots = _all_data_roots()
    receipt = {}
    owner_root: Path | None = None
    for cand in roots:
        item = read_json(cand / ("request-" + key(request_id) + ".json"), {})
        if isinstance(item, dict) and item.get("result", {}).get("requestId") == request_id:
            receipt = item
            owner_root = cand
            break
    ack = receipt.get("result", {})
    if ack.get("requestId") != request_id or owner_root is None:
        raise ConfigUsageError("No matching App receipt. Inspect the App before retrying")
    if ack.get("status") == "delivered":
        return {**ack, "deliveryState": "delivered"}
    if ack.get("status") == "adopted":
        return {**ack, "deliveryState": "completed"}
    if ack.get("status") != "accepted":
        return {**ack, "deliveryState": "delivery_unknown" if ack.get("status") == "delivery_unknown" else ack.get("status")}
    cid = str(uuid.UUID(ack["conversationId"]))
    record = _session(owner_root, cid, ack["project"])
    if record["requestId"] != request_id:
        return {"status": "superseded", "deliveryState": "completed", "conversationId": cid, "project": ack["project"],
                "requestId": request_id}
    obs = _observe(owner_root, cid, record, foreground=True)
    dstate = {"completed": "completed", "failed": "failed", "delivery_unknown": "delivery_unknown"}.get(
        obs.get("status"), "delivered"
    )
    return {**obs, "deliveryState": dstate}


def notify_conversation(
    *,
    conversation: str,
    message: str,
    request_id: str,
    project: str | None = None,
    title: str | None = None,
) -> dict:
    """Send a lightweight agent notification (no --as-user, no history/Stop check) to an App conversation."""
    try:
        cid = str(uuid.UUID(str(conversation)))
    except (ValueError, TypeError) as err:
        raise ConfigUsageError(f"Invalid conversation UUID '{conversation}'") from err
    if not isinstance(message, str) or not message.strip() or not isinstance(request_id, str) or not request_id.strip():
        raise ConfigUsageError("A nonblank message and request ID are required")
    proj, root = _resolve_target_project_and_root(project, cid, probe_running_sidecars=True)
    req = {
        "action": "notify",
        "project": proj,
        "conversationId": cid,
        "message": message,
        "requestId": request_id.strip(),
        "title": title,
    }
    return _exchange(root, req)


def run(args, message):
    action = args.app_action
    if action == "setup":
        return setup(args.apply)
    if action == "doctor":
        return doctor()
    if action == "projects":
        return {"projects": list_projects(), "sidecars": list_hmux_sidecars()}
    if action == "attach":
        return attach(args.project, sidecar_id=getattr(args, "sidecar", None), apply=args.apply)
    if action == "detach":
        return detach(project_ref=getattr(args, "project", None), sidecar_id=getattr(args, "sidecar", None), apply=args.apply)
    if action == "serve":
        sid = getattr(args, "sidecar", "hmux") or "hmux"
        return _serve(_data(sid), sidecar_id=sid)
    if action == "observe-stop":
        try:
            _stop_all(json.load(sys.stdin))
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            pass  # Observation is optional and must never hold a conversation open.
        return {"decision": "allow"}
    if action == "recover":
        return recover_request(args.request_id, project=getattr(args, "project", None))
    if action == "notify":
        return notify_conversation(
            conversation=str(args.conversation),
            message=message or "",
            request_id=str(getattr(args, "request_id", "") or ""),
            project=getattr(args, "project", None),
            title=getattr(args, "title", None),
        )

    cid = str(args.conversation) if action != "create" else None
    proj, root = _resolve_target_project_and_root(
        getattr(args, "project", None),
        cid,
        probe_running_sidecars=action in ("notify", "adopt"),
    )
    if action in ("read", "wait"):
        if getattr(args, "timeout", 0) < 0:
            raise ConfigUsageError("Timeout must be nonnegative")
        record = _session(root, cid, proj)
        deadline = time.monotonic() + getattr(args, "timeout", 0)
        while True:
            result = _observe(root, cid, record)
            if action == "read" or result["status"] != "pending":
                return result
            if time.monotonic() >= deadline:
                return {**result, "status": "timeout"}
            time.sleep(1)
    req = {"action": action, "project": proj, "conversationId": cid}
    if action in ("create", "send", "notify"):
        if not message or not message.strip() or not args.request_id.strip():
            raise ConfigUsageError("A nonblank message and request ID are required")
        req.update(message=message, requestId=args.request_id)
        if action in ("create", "send"):
            req["model"] = args.model
        if action in ("create", "notify"):
            req["title"] = getattr(args, "title", None)
        if action == "send":
            req["after"] = args.after
    elif action == "adopt":
        rid = (getattr(args, "request_id", None) or f"adopt-{cid}").strip()
        if not rid:
            raise ConfigUsageError("Request ID must not be empty")
        req.update(requestId=rid, model=getattr(args, "model", None))
        store = _adopt_store(args)
        with FileLock(_adopt_lock_path(store, cid), timeout=15):
            _check_adoptable_overlay(store, cid, proj)
            result = _exchange(root, req)
            if result.get("status") == "adopted":
                return _ensure_adopted_overlay(args, result, store=store)
            return result
    return _exchange(root, req)


def _sidecar_slug(name_or_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name_or_id.lower()).strip("-")[:24]
    if not slug:
        slug = key(name_or_id)[:8]
    return f"hmux-{slug}"


def _validate_sidecar_id(sidecar_id: str) -> str:
    cleaned = (sidecar_id or "").strip()
    if not _SIDECAR_ID_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ConfigUsageError(f"Invalid sidecar ID '{sidecar_id}'")
    return cleaned


def _proposed_observer_entry(home: Path) -> tuple[Path, dict, dict]:
    hooks = home / "hooks.json"
    handlers = read_json(hooks, {})
    if not isinstance(handlers, dict):
        raise ConfigUsageError("Expected JSON object for hooks.json")
    old = handlers.get("hmux-observe", {})
    events = old.get("Stop", []) if isinstance(old, dict) else []
    if old and (len(events) != 1 or "agy-app observe-stop" not in events[0].get("command", "")):
        raise ConfigUsageError("The hmux-observe name is already in use")
    argv = build_hmux_subprocess_argv(["agy-app", "observe-stop"])
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    entry = events[0] if events else {"type": "command", "timeout": 5}
    proposed_hooks = {**handlers, "hmux-observe": {**old, "Stop": [{**entry, "command": command}]}}
    return hooks, handlers, proposed_hooks


def setup(apply):
    """Only own the hmux command and observer. The App owns enablement and project selection."""
    from .harnesses.setup import BACKUP_DIR, _restore, _snapshot, _validate_path

    home = _config_home().resolve()
    manifest = home / "sidecars/hmux/sidecar.json"
    hooks, handlers, proposed_hooks = _proposed_observer_entry(home)
    for path in (manifest, hooks):
        _validate_path(home, path)
        if path.is_symlink():
            raise ConfigUsageError(f"Refusing to replace a linked file: {path}")
    sidecar = read_json(manifest, {})
    if not isinstance(sidecar, dict):
        raise ConfigUsageError("Expected JSON objects for App sidecar and hooks")
    if sidecar and not _is_hmux_sidecar_manifest(sidecar):
        raise ConfigUsageError("The hmux sidecar name is already in use")
    argv = build_hmux_subprocess_argv(["agy-app", "serve"])
    proposed = {
        hooks: proposed_hooks,
        manifest: {"restart_policy": "on-failure", **sidecar, "command": argv[0], "args": argv[1:]},
    }
    original = {manifest: sidecar, hooks: handlers}
    changes = [p for p in proposed if proposed[p] != original[p]]
    result = {"changes": [str(p) for p in changes], "applied": False,
              "next": "Enable hmux in the App and run hmux agy-app doctor"}
    if not apply or not changes:
        return result
    with FileLock(_data("hmux") / "client.lock", timeout=0):
        if any(read_json(p, {}) != original[p] for p in changes):
            raise ConfigUsageError("App configuration changed during setup. Run setup again")
        backup, record = _snapshot(home, home / BACKUP_DIR, "agy-app", changes)
        try:
            for path in changes:
                atomic_json(path, proposed[path])
        except OSError:
            _restore(home, backup, record)
            raise
    return {**result, "applied": True, "backup": str(backup)}


def attach(project_ref: str, *, sidecar_id: str | None = None, apply: bool = False) -> dict:
    """Attach an additional hmux sidecar bound to an existing Antigravity App project."""
    from .harnesses.setup import BACKUP_DIR, _restore, _snapshot, _validate_path

    proj = resolve_project_ref(project_ref, require_file=True)
    pid, pname = proj["projectId"], proj["name"]
    existing = [sc for sc in list_hmux_sidecars() if sc["enabled"] and sc["projectId"] == pid]
    if existing:
        return {
            "alreadyAttached": True,
            "sidecarId": existing[0]["sidecarId"],
            "projectId": pid,
            "projectName": pname,
            "changes": [],
            "applied": False,
            "running": existing[0]["running"],
        }

    home = _config_home().resolve()
    sid = _validate_sidecar_id(sidecar_id or _sidecar_slug(pname))
    if sid == "hmux":
        raise ConfigUsageError("Use a dedicated sidecar ID (e.g. hmux-<project>) to preserve the default hmux sidecar")
    manifest = home / "sidecars" / sid / "sidecar.json"
    cfg_path = home / "config.json"
    hooks, handlers, proposed_hooks = _proposed_observer_entry(home)
    for path in (manifest, cfg_path, hooks):
        _validate_path(home, path)
        if path.is_symlink():
            raise ConfigUsageError(f"Refusing to replace a linked file: {path}")

    old_manifest = read_json(manifest, {})
    old_cfg = read_json(cfg_path, {})
    if not isinstance(old_manifest, dict) or not isinstance(old_cfg, dict):
        raise ConfigUsageError("Expected JSON objects for sidecar manifest and config.json")
    if old_manifest and not _is_hmux_sidecar_manifest(old_manifest):
        raise ConfigUsageError(f"Sidecar '{sid}' is already in use by another tool")
    old_sidecars = old_cfg.get("sidecars", {})
    if not isinstance(old_sidecars, dict):
        raise ConfigUsageError("Expected JSON object for config.json sidecars")
    if sid in old_sidecars and old_sidecars[sid].get("projectId") not in (None, pid):
        raise ConfigUsageError(f"Sidecar '{sid}' is already bound to another project")

    argv = build_hmux_subprocess_argv(["agy-app", "serve", "--sidecar", sid])
    new_manifest = {
        "restart_policy": "on-failure",
        "display_name": f"hmux · {pname}",
        "description": f"hmux App sidecar attached to project {pname}",
        **old_manifest,
        "command": argv[0],
        "args": argv[1:],
    }
    new_cfg = {
        **old_cfg,
        "sidecars": {
            **old_sidecars,
            sid: {**old_sidecars.get(sid, {}), "enabled": True, "projectId": pid, "schemaVersion": 1},
        },
    }
    proposed = {manifest: new_manifest, cfg_path: new_cfg, hooks: proposed_hooks}
    original = {manifest: old_manifest, cfg_path: old_cfg, hooks: handlers}
    changes = [p for p in proposed if proposed[p] != original[p]]
    result = {
        "sidecarId": sid,
        "projectId": pid,
        "projectName": pname,
        "changes": [str(p) for p in changes],
        "applied": False,
        "securityNote": "Processes under this OS user can invoke agentapi with this project's permissions.",
        "next": "Run hmux agy-app doctor to confirm the App hot-loaded the attached sidecar",
    }
    if not apply or not changes:
        return result
    with FileLock(_data(sid) / "client.lock", timeout=0):
        if any(read_json(p, {}) != original[p] for p in changes):
            raise ConfigUsageError("App configuration changed during attach. Run attach again")
        backup, record = _snapshot(home, home / BACKUP_DIR, f"agy-app-attach-{sid}", changes)
        try:
            for path in changes:
                atomic_json(path, proposed[path])
        except OSError:
            _restore(home, backup, record)
            raise
    return {**result, "applied": True, "backup": str(backup)}


def detach(*, project_ref: str | None = None, sidecar_id: str | None = None, apply: bool = False) -> dict:
    """Detach an attached hmux project sidecar without touching the project itself."""
    from .harnesses.setup import BACKUP_DIR, _restore, _snapshot, _validate_path

    if not project_ref and not sidecar_id:
        raise ConfigUsageError("Specify --project or --sidecar to detach")
    sidecars = list_hmux_sidecars()
    target = None
    if sidecar_id:
        cleaned = _validate_sidecar_id(sidecar_id)
        target = next((sc for sc in sidecars if sc["sidecarId"] == cleaned), None)
    else:
        pid = resolve_project_ref(str(project_ref))["projectId"]
        target = next((sc for sc in sidecars if sc["projectId"] == pid), None)
    if target is None:
        raise ConfigUsageError("No matching attached hmux sidecar found")
    sid = target["sidecarId"]
    if sid == "hmux" and not sidecar_id:
        raise ConfigUsageError("Refusing to detach default 'hmux' sidecar via --project; pass --sidecar hmux explicitly")

    home = _config_home().resolve()
    manifest = home / "sidecars" / sid / "sidecar.json"
    cfg_path = home / "config.json"
    proj_path = (home / "projects" / f"{target['projectId']}.json") if target.get("projectId") else None
    check_paths = [manifest, cfg_path, *([proj_path] if proj_path is not None else [])]
    for path in check_paths:
        _validate_path(home, path)
        if path.is_symlink():
            raise ConfigUsageError(f"Refusing to modify linked file: {path}")
    old_cfg = read_json(cfg_path, {})
    old_sidecars = old_cfg.get("sidecars", {}) if isinstance(old_cfg, dict) else {}
    old_manifest = read_json(manifest, {}) if manifest.is_file() else None
    if old_manifest is not None and not _is_hmux_sidecar_manifest(old_manifest):
        raise ConfigUsageError(f"Refusing to detach sidecar '{sid}' because its manifest is not owned by hmux")
    old_proj = read_json(proj_path, {}) if (proj_path is not None and proj_path.is_file()) else None
    clear_proj_sidecar = (
        isinstance(old_proj, dict)
        and isinstance(old_proj.get("sidecar"), dict)
        and old_proj["sidecar"].get("sidecarId") == sid
    )
    changes: list[Path] = []
    if isinstance(old_sidecars, dict) and sid in old_sidecars:
        changes.append(cfg_path)
    if manifest.is_file():
        changes.append(manifest)
    if clear_proj_sidecar and proj_path is not None:
        changes.append(proj_path)
    result = {
        "sidecarId": sid,
        "projectId": target.get("projectId"),
        "projectName": target.get("projectName"),
        "changes": [str(p) for p in changes],
        "applied": False,
    }
    if not apply or not changes:
        return result
    with FileLock(_data(sid) / "client.lock", timeout=0):
        if cfg_path in changes and read_json(cfg_path, {}) != old_cfg:
            raise ConfigUsageError("App configuration changed during detach. Run detach again")
        if clear_proj_sidecar and proj_path is not None and read_json(proj_path, {}) != old_proj:
            raise ConfigUsageError("App project configuration changed during detach. Run detach again")
        if manifest in changes and not _is_hmux_sidecar_manifest(read_json(manifest, {})):
            raise ConfigUsageError(f"Refusing to detach sidecar '{sid}' because its manifest changed")
        backup, record = _snapshot(home, home / BACKUP_DIR, f"agy-app-detach-{sid}", changes)
        try:
            if cfg_path in changes:
                new_sidecars = {k: v for k, v in old_sidecars.items() if k != sid}
                atomic_json(cfg_path, {**old_cfg, "sidecars": new_sidecars})
            if manifest in changes:
                manifest.unlink(missing_ok=True)
                try:
                    manifest.parent.rmdir()
                except OSError:
                    pass
            if clear_proj_sidecar and proj_path is not None and isinstance(old_proj, dict):
                cleaned_proj = {k: v for k, v in old_proj.items() if k != "sidecar"}
                atomic_json(proj_path, cleaned_proj)
        except OSError:
            _restore(home, backup, record)
            raise
    return {**result, "applied": True, "backup": str(backup)}


def project_id(preferred: str | None = None) -> str:
    if preferred:
        pid = resolve_project_ref(preferred)["projectId"]
        data_dir_for_project(pid)
        return pid
    settings = read_json(_config_home() / "config.json", {})
    entry = settings.get("sidecars", {}).get("hmux", {}) if isinstance(settings, dict) else {}
    project = entry.get("projectId") if isinstance(entry, dict) else None
    if isinstance(entry, dict) and entry.get("enabled") is True and isinstance(project, str) and project.strip():
        return project.strip()
    enabled = [sc for sc in list_hmux_sidecars() if sc["enabled"] and sc["projectId"]]
    if len(enabled) == 1:
        return str(enabled[0]["projectId"])
    raise ConfigUsageError("Enable the hmux App sidecar and bind a project. Run hmux agy-app doctor")


def is_project_available(project: str) -> bool:
    try:
        _, root = data_dir_for_project(project)
    except ConfigUsageError:
        return False
    return _sidecar_running(root)


def doctor():
    root = _data("hmux")
    sidecars = list_hmux_sidecars()
    try:
        project_id()
        configured = True
    except (ValueError, OSError, AttributeError):
        configured = any(sc["enabled"] for sc in sidecars)
    running = _sidecar_running(root) or any(sc["enabled"] and sc["running"] for sc in sidecars)
    try:
        observer = read_json(_config_home() / "hooks.json", {}).get("hmux-observe", {})
        observer_configured = observer.get("enabled", True) and any(
            "agy-app observe-stop" in entry.get("command", "") for entry in observer.get("Stop", []))
    except (ValueError, OSError, AttributeError, TypeError):
        observer_configured = False
    return {
        "configured": configured,
        "sidecarRunning": running,
        "globalObserverConfigured": observer_configured,
        "available": configured and running,
        "dataDirectory": str(root),
        "sidecars": sidecars,
    }


def run_turn(session, request_id, model, message, accepted):
    """One native turn under the usual detached runner's exclusive session lock."""
    project = session["appProject"]
    _, root = data_dir_for_project(project, allow_default_fallback=True)
    cid = session.get("nativeSessionId")
    req = {"action": "send" if cid else "create", "conversationId": cid,
           "project": project, "message": message, "model": model, "requestId": request_id,
           "title": None if cid else session.get("title")}
    if cid:
        req["after"] = session["appRequest"]
    ack = _exchange(root, req)
    if ack.get("status") == "failed":
        raise ValueError(ack.get("error") or "App refused delivery")
    if ack.get("status") != "accepted":
        return {"status": "delivery_unknown", "deliveryState": "delivery_unknown",
                "error": "Inspect hmux recover --request-id before retrying"}
    native = str(uuid.UUID(ack["conversationId"]))
    if ack.get("requestId") != request_id or ack.get("project") != project or cid and cid != native:
        raise ValueError("App acknowledgement mismatch")
    accepted(native)
    record = _session(root, native, project)
    if record["requestId"] != request_id:
        raise ValueError("App conversation advanced during delivery")
    deadline = time.monotonic() + 3600
    previous = None
    while True:
        # Check file signatures while waiting. Never repeatedly rescan a long unchanged history.
        signature = []
        for path in (_transcript(native), root / (native + ".stop")):
            try:
                signature.append(path.stat().st_mtime_ns)
            except FileNotFoundError:
                signature.append(None)
        if previous != signature:
            result = _observe(root, native, record, foreground=True)
            if result["status"] != "pending":
                return result
            previous = signature
        if time.monotonic() >= deadline:
            raise ValueError("App completion unconfirmed. Inspect the App and observer before sending again")
        time.sleep(0.5)
