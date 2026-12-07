"""Tests for offline mail, symmetric identity (--as), payload limits, formatting, and GC."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time

import pytest

from codex_provider_runtime import cli, gc as gc_mod
from codex_provider_runtime.config import ConfigUsageError
from codex_provider_runtime.gc import run_gc
from codex_provider_runtime.inbox import CursorStore, InboxStore, MAX_INBOX_EVENT_BYTES
from codex_provider_runtime.mail import MAX_MAIL_BODY_BYTES, MailStore, MailUsageError
from codex_provider_runtime.state import FileLock


async def test_mail_single_table_concurrent_send_and_per_reader_ack(tmp_path):
    store = MailStore(tmp_path / "state")

    # Concurrent sends from 10 senders into the same scope.
    async def send_one(idx: int):
        return await store.send(
            scope="lean",
            sender=f"worker-{idx}",
            to=["main", "algo-core"],
            allow_new=True,
            priority="blocking" if idx == 0 else "normal",
            subject=f"Delivery #{idx}",
            body=f"Details for item {idx}",
            refs=[f"/work/doc-{idx}.md"],
        )

    results = await asyncio.gather(*(send_one(i) for i in range(10)))
    seqs = sorted(r["message"]["seq"] for r in results)
    assert seqs == list(range(1, 11))

    # Broadcast message
    bcast = await store.send(
        scope="lean",
        sender="main",
        broadcast=True,
        subject="Infra V2 cutover",
        body="All topics please read.",
    )
    assert bcast["message"]["to"] == ["*"]
    assert bcast["message"]["seq"] == 11

    # Single-table invariant: exactly 4 fixed files inside scope dir!
    scope_files = sorted(p.name for p in store.scope_dir("lean").iterdir())
    assert scope_files == [".lock", "acks.jsonl", "messages.jsonl", "readers.json"] or scope_files == [
        ".lock", "messages.jsonl", "readers.json"
    ]

    # main checks mail: sees 10 direct + 1 broadcast = 11 unread (including 1 blocking).
    chk_main = await store.check(scope="lean", reader="main")
    assert chk_main["scope"] == "lean"
    assert chk_main["storePath"] == str(store.scope_dir("lean"))
    assert chk_main["unreadCount"] == 11
    assert chk_main["directUnreadCount"] == 10
    assert chk_main["broadcastUnreadCount"] == 1
    assert chk_main["blockingUnreadCount"] == 1

    # Brand-new reader checking for the first time STILL sees the historical broadcast (never silently skipped).
    chk_new = await store.check(scope="lean", reader="topic-new")
    assert chk_new["unreadCount"] == 1
    assert chk_new["directUnreadCount"] == 0
    assert chk_new["broadcastUnreadCount"] == 1

    # main acks broadcast + m-1; algo-core still sees all 11 unread!
    ack1 = await store.ack(scope="lean", reader="main", mail_id="m-1", note="noted")
    assert ack1["ackedCount"] == 1
    ack_dup = await store.ack(scope="lean", reader="main", mail_id="m-1", note="duplicate")
    assert ack_dup["ackedCount"] == 0
    assert ack_dup["alreadyAcked"] == ["m-1"]

    ack_bcast = await store.ack(scope="lean", reader="main", mail_id="m-11")
    assert ack_bcast["ackedCount"] == 1

    chk_main_after = await store.check(scope="lean", reader="main")
    assert chk_main_after["unreadCount"] == 9
    assert chk_main_after["broadcastUnreadCount"] == 0

    chk_algo = await store.check(scope="lean", reader="algo-core")
    assert chk_algo["unreadCount"] == 11
    assert chk_algo["broadcastUnreadCount"] == 1

    # Still exactly 4 fixed files after acks!
    assert sorted(p.name for p in store.scope_dir("lean").iterdir()) == [
        ".lock", "acks.jsonl", "messages.jsonl", "readers.json"
    ]


async def test_mail_typo_guard_unauthorized_ack_through_race_and_replies(tmp_path):
    store = MailStore(tmp_path / "state")

    # Checking registers reader so others can send without --new.
    await store.check(scope="proj", reader="lean-algo")

    # Sending to a typo without --new fails with did-you-mean suggestion.
    with pytest.raises(MailUsageError, match="lean-algo"):
        await store.send(scope="proj", sender="main", to=["lean-algo-core"], subject="Hi")

    # Sending to registered reader works without --new.
    m1 = await store.send(
        scope="proj",
        sender="main",
        to=["lean-algo"],
        subject="Spec freeze",
        body="Initial spec",
    )
    assert m1["message"]["id"] == "m-1"

    # Unauthorized reader cannot ack direct mail.
    with pytest.raises(MailUsageError, match="not a recipient"):
        await store.ack(scope="proj", reader="bystander", mail_id="m-1")

    # Reply defaults to sender only + auto-fills "Re: " subject.
    m2 = await store.send(
        scope="proj",
        sender="lean-algo",
        in_reply_to="m-1",
        body="Confirmed.",
    )
    assert m2["message"]["to"] == ["main"]
    assert m2["message"]["subject"] == "Re: Spec freeze"
    assert m2["message"]["inReplyTo"] == "m-1"

    # Multi-recipient mail + reply-all excludes self.
    m3 = await store.send(
        scope="proj",
        sender="main",
        to=["lean-algo", "perf-data"],
        allow_new=True,
        subject="Sync",
    )
    m4 = await store.send(
        scope="proj",
        sender="perf-data",
        in_reply_to=m3["message"]["id"],
        reply_all=True,
        body="Ready",
    )
    assert m4["message"]["to"] == ["main", "lean-algo"]

    # read_mail is strictly read-only and includes replies + acks.
    read_m1 = store.read_mail(scope="proj", mail_id="m-1")
    assert read_m1["acks"] == []
    assert [r["id"] for r in read_m1["replies"]] == ["m-2"]
    assert (await store.check(scope="proj", reader="lean-algo"))["unreadCount"] == 3  # m-1, m-3, m-4

    # ack --through SEQ does not swallow newer mail arriving after SEQ!
    b1 = await store.send(scope="proj", sender="main", broadcast=True, subject="B1")  # seq 5
    b2 = await store.send(scope="proj", sender="main", broadcast=True, subject="B2")  # seq 6
    ack_thru = await store.ack(
        scope="proj", reader="perf-data", through_seq=b1["message"]["seq"], broadcast_only=True
    )
    assert ack_thru["ackedIds"] == [b1["message"]["id"]]
    # b2 (seq 6) and direct m-3 (seq 3) remain unread!
    listed = await store.list_mail(scope="proj", reader="perf-data", state="unread")
    assert [m["id"] for m in listed["messages"]] == [m3["message"]["id"], b2["message"]["id"]]


async def test_mail_idempotency_body_file_snapshot_and_notify_inbox_bridge(tmp_path):
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    mail = MailStore(state_dir)
    inboxes = InboxStore(state_dir, run_dir)

    # Seed existing channel to verify similar-channel warning on typo.
    await inboxes.push("lean-coord", kind="milestone", summary="boot", sender="main")

    # Arm doorbell listener on lean-coord before sending mail with --notify-inbox.
    p = cli.parser()
    wait_task = asyncio.create_task(
        cli.run(
            p.parse_args([
                "--home", str(tmp_path / "home"),
                "--state-dir", str(state_dir),
                "wait", "--inbox", "lean-coord", "--inbox-kind", "mail",
                "--consumer", "coord-watcher", "--timeout", "5",
            ])
        )
    )
    await asyncio.sleep(0.15)

    body_file = tmp_path / "report.md"
    body_file.write_text("Original snapshot text", encoding="utf-8")

    # Send via CLI with --body-file, --request-id, and --notify-inbox.
    sent = await cli.run(
        p.parse_args([
            "--home", str(tmp_path / "home"),
            "--state-dir", str(state_dir),
            "mail", "send",
            "--as", "perf-data",
            "--scope", "lean",
            "--to", "main", "--new",
            "--priority", "blocking",
            "--subject", "Perf freeze",
            "--body-file", str(body_file),
            "--request-id", "req-freeze-1",
            "--notify-inbox", "lean-coord",
        ])
    )
    assert sent["deduplicated"] is False
    assert sent["notifiedInbox"]["channel"] == "lean-coord"

    # Mutate original file afterwards: stored mail must preserve the snapshot!
    body_file.write_text("Mutated later on disk", encoding="utf-8")
    read_back = mail.read_mail(scope="lean", mail_id=sent["message"]["id"])
    assert read_back["message"]["body"] == "Original snapshot text"

    # Doorbell waiter should wake up immediately with pointer-only mail payload.
    woke = await wait_task
    assert woke["status"] == "events"
    assert len(woke["events"]) == 1
    ev = woke["events"][0]
    assert ev["kind"] == "inbox_message"
    assert ev["inboxKind"] == "mail"
    assert ev["severity"] == "warning"
    assert ev["payload"]["mailId"] == "m-1"
    assert ev["payload"]["scope"] == "lean"
    assert "body" not in ev["payload"]

    # Retry with exact same (from, request-id): deduplicated, NO second inbox push!
    seq_before = inboxes.latest_seq("lean-coord")
    body_file.write_text("Original snapshot text", encoding="utf-8")
    retry = await cli.run(
        p.parse_args([
            "--home", str(tmp_path / "home"),
            "--state-dir", str(state_dir),
            "mail", "send",
            "--as", "perf-data",
            "--scope", "lean",
            "--to", "main",
            "--priority", "blocking",
            "--subject", "Perf freeze",
            "--body-file", str(body_file),
            "--request-id", "req-freeze-1",
            "--notify-inbox", "lean-coord",
        ])
    )
    assert retry["deduplicated"] is True
    assert "notifiedInbox" not in retry
    assert inboxes.latest_seq("lean-coord") == seq_before

    # Same request-id with different subject fails with MailUsageError!
    with pytest.raises(MailUsageError, match="different mail message"):
        await mail.send(
            scope="lean",
            sender="perf-data",
            to=["main"],
            subject="Different subject",
            request_id="req-freeze-1",
        )

    # If --notify-inbox fails, mail is STILL saved and a warning is returned.
    class BrokenInbox:
        async def push(self, *args, **kwargs):
            raise OSError("disk hiccup")

    res_warn = await mail.send(
        scope="lean",
        sender="perf-data",
        to=["main"],
        subject="Still saved",
        notify_inbox="lean-coord",
        inbox_store=BrokenInbox(),
    )
    assert res_warn["message"]["id"] == "m-2"
    assert "warning" in res_warn and "disk hiccup" in res_warn["warning"]


async def test_size_guardrails_and_similar_inbox_channel_warning(tmp_path):
    state_dir = tmp_path / "state"
    mail = MailStore(state_dir)
    inboxes = InboxStore(state_dir, tmp_path / "run")

    # Oversized mail body rejected.
    with pytest.raises(MailUsageError, match="exceeds"):
        await mail.send(
            scope="s",
            sender="a",
            to=["b"],
            allow_new=True,
            subject="Too big",
            body="x" * (MAX_MAIL_BODY_BYTES + 10),
        )

    # Oversized inbox payload rejected.
    with pytest.raises(ValueError, match="exceeds"):
        await inboxes.push(
            "chan",
            kind="milestone",
            summary="big",
            payload={"blob": "y" * (MAX_INBOX_EVENT_BYTES + 10)},
        )

    # Similar new inbox channel produces non-fatal warning.
    await inboxes.push("lean-algo", kind="milestone", summary="first")
    typo = await inboxes.push("lean-algo-core", kind="milestone", summary="second")
    assert "warning" in typo and "lean-algo" in typo["warning"]


def test_cli_identity_precedence_formatting_and_exit_codes(tmp_path, monkeypatch, capsys):
    state_dir = tmp_path / "state"
    home_dir = tmp_path / "home"
    monkeypatch.setenv("CPR_AGENT", "env-agent")
    monkeypatch.setenv("CPR_SCOPE", "env-scope")

    # Conflicting --as and --sender -> exit 2.
    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "--as", "alpha", "--sender", "beta",
        "mail", "check",
    ])
    assert rc == 2
    assert "Conflicting" in capsys.readouterr().err

    # CPR_AGENT + CPR_SCOPE fallback works cleanly.
    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "mail", "send", "--to", "receiver", "--new", "--subject", "Hello", "--body", "Line 1\nLine 2",
    ])
    assert rc == 0
    sent_out = json.loads(capsys.readouterr().out)
    assert sent_out["scope"] == "env-scope"
    assert sent_out["message"]["from"] == "env-agent"

    # --as overrides CPR_AGENT; text & md formatting include resolved scope & storePath.
    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "mail", "check", "--as", "receiver", "--format", "text",
    ])
    assert rc == 0
    chk_text = capsys.readouterr().out
    assert "scope=env-scope" in chk_text
    assert str(state_dir / "mail" / "env-scope") in chk_text
    assert "m-1" in chk_text

    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "mail", "list", "--as", "receiver", "--format", "text",
    ])
    assert rc == 0
    list_text = capsys.readouterr().out
    assert "[NEW] m-1" in list_text

    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "mail", "read", "--id", "m-1", "--format", "md",
    ])
    assert rc == 0
    md_out = capsys.readouterr().out
    assert "# m-1: Hello" in md_out
    assert "Line 1" in md_out

    # Unknown recipient without --new maps to exit code 2.
    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "mail", "send", "--to", "reciever", "--subject", "Typo",
    ])
    assert rc == 2
    assert "receiver" in capsys.readouterr().err

    # inbox list --format text works cleanly.
    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "inbox", "push", "--as", "env-agent", "--channel", "alerts", "--kind", "milestone", "--summary", "Ready",
    ])
    assert rc == 0
    capsys.readouterr()
    rc = cli.main([
        "--home", str(home_dir), "--state-dir", str(state_dir),
        "inbox", "list", "--channel", "alerts", "--format", "text",
    ])
    assert rc == 0
    assert "[milestone]" in capsys.readouterr().out


async def test_gc_cleans_stale_receipts_watches_and_trims_inbox_preserving_seq(tmp_path):
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    now = 2_000_000_000.0
    old_ts = now - 20 * 86400
    recent_ts = now - 2 * 86400

    # Create stale & active receipts
    rdir = state_dir / "receipts"
    rdir.mkdir(parents=True)
    for name, payload, mtime in [
        ("stale_ok", {"state": "succeeded"}, old_ts),
        ("stale_pending", {"state": "pending"}, old_ts),
        ("fresh_ok", {"state": "succeeded"}, recent_ts),
        ("locked_ok", {"state": "succeeded"}, old_ts),
    ]:
        j = rdir / f"{name}.json"
        lk = rdir / f"{name}.lock"
        j.write_text(json.dumps(payload), encoding="utf-8")
        lk.write_bytes(b"\0")
        os.utime(j, (mtime, mtime))
        os.utime(lk, (mtime, mtime))

    # Create stale finished watch & live-PID watch
    wdir = state_dir / "watches"
    wdir.mkdir(parents=True)
    dead_j = wdir / "dead_w.json"
    dead_log = wdir / "dead_w.log"
    dead_j.write_text(json.dumps({"state": "delivered", "pid": 99999999}), encoding="utf-8")
    dead_log.write_text("done\n", encoding="utf-8")
    os.utime(dead_j, (old_ts, old_ts))
    os.utime(dead_log, (old_ts, old_ts))

    live_j = wdir / "live_w.json"
    live_j.write_text(json.dumps({"state": "running", "pid": os.getpid()}), encoding="utf-8")
    os.utime(live_j, (old_ts, old_ts))

    # Create mail & cursor (must NEVER be touched by gc)
    mail = MailStore(state_dir)
    await mail.send(scope="keep", sender="a", to=["b"], allow_new=True, subject="Permanent")

    # Create inbox with 2 old events and 1 recent event
    inboxes = InboxStore(state_dir, run_dir)
    await inboxes.push("ch1", kind="progress", summary="old-1")
    await inboxes.push("ch1", kind="progress", summary="old-2")
    await inboxes.push("ch1", kind="milestone", summary="new-3")
    # Rewrite timestamps on ch1 to simulate age
    ev_path = inboxes.events_path("ch1")
    rows = [json.loads(line) for line in ev_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows[0]["ts"] = old_ts
    rows[1]["ts"] = old_ts
    rows[2]["ts"] = recent_ts
    ev_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    # Hold lock on locked_ok during GC
    with FileLock(rdir / "locked_ok.lock", timeout=1):
        dry = run_gc(state_dir, run_dir, max_age_days=14, trim_inbox_days=7, dry_run=True, now=now)
        assert dry["dryRun"] is True
        assert dry["receiptsFilesRemoved"] == 1  # stale_ok.json
        assert dry["watchesFilesRemoved"] == 2  # dead_w.json + dead_w.log
        assert dry["inboxEventsTrimmed"] == 2
        assert dry["skippedActive"] >= 3  # stale_pending, locked_ok, live_w
        assert (rdir / "stale_ok.json").exists()

        applied = run_gc(state_dir, run_dir, max_age_days=14, trim_inbox_days=7, dry_run=False, now=now)
        assert applied["dryRun"] is False
        assert not (rdir / "stale_ok.json").exists()
        assert (rdir / "stale_ok.lock").exists()
        assert (rdir / "stale_pending.json").exists()
        assert (rdir / "fresh_ok.json").exists()
        assert (rdir / "locked_ok.json").exists()
        assert not dead_j.exists() and not dead_log.exists()
        assert live_j.exists()

    # Mail untouched
    assert mail.read_mail(scope="keep", mail_id="m-1")["message"]["subject"] == "Permanent"

    # Inbox retained only new-3 AND monotonic high-watermark seq stays 3 -> next push gets seq 4!
    kept, high = inboxes.read("ch1")
    assert [r["seq"] for r in kept] == [3]
    assert high == 3
    pushed = await inboxes.push("ch1", kind="milestone", summary="after-trim")
    assert pushed["seq"] == 4


async def test_hydrogen_review_regressions(tmp_path):
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    mail = MailStore(state_dir)

    # 1. Broadcast reply (default -> sender only; --reply-all -> ["*"]), self-reply, dup --to dedup, 200-char Re: truncation
    long_subj = "A" * 200
    bcast = await mail.send(scope="edge", sender="lead", broadcast=True, subject=long_subj)
    rep_direct = await mail.send(scope="edge", sender="worker", in_reply_to=bcast["message"]["id"], body="ack")
    assert rep_direct["message"]["to"] == ["lead"]
    assert len(rep_direct["message"]["subject"]) == 200 and rep_direct["message"]["subject"].startswith("Re: ")

    rep_all = await mail.send(scope="edge", sender="worker", in_reply_to=bcast["message"]["id"], reply_all=True, body="all")
    assert rep_all["message"]["to"] == ["*"]

    self_m = await mail.send(scope="edge", sender="lead", to=["lead", "lead"], subject="Note to self")
    assert self_m["message"]["to"] == ["lead"]
    self_rep = await mail.send(scope="edge", sender="lead", in_reply_to=self_m["message"]["id"], reply_all=True, body="again")
    assert self_rep["message"]["to"] == ["lead"]

    # Mutually exclusive / invalid argument checks
    with pytest.raises(MailUsageError):
        await mail.send(scope="edge", sender="lead", to=["worker"], broadcast=True, subject="bad")
    with pytest.raises(MailUsageError):
        await mail.ack(scope="edge", reader="worker", mail_id=bcast["message"]["id"], broadcast_only=True)
    with pytest.raises(MailUsageError):
        await mail.check(scope="edge", reader="worker", limit=-1)

    # --limit 0 text check distinguishes omitted previews from empty mailbox
    chk0 = await mail.check(scope="edge", reader="worker", limit=0)
    assert chk0["unreadCount"] >= 1
    from codex_provider_runtime.mail import format_mail_check_text
    assert "omitted by --limit 0" in format_mail_check_text(chk0)

    # 2. GC: 0-byte lock not mutated on dry-run; pending watcher without pid skipped; corrupt JSON skipped; full inbox trim preserves lastSeq
    now = 2_000_000_000.0
    old_ts = now - 30 * 86400
    rdir = state_dir / "receipts"
    rdir.mkdir(parents=True, exist_ok=True)
    zero_lock = rdir / "orphan_zero.lock"
    zero_lock.write_bytes(b"")
    os.utime(zero_lock, (old_ts, old_ts))
    (rdir / "corrupt.json").write_text("{broken", encoding="utf-8")
    os.utime(rdir / "corrupt.json", (old_ts, old_ts))

    wdir = state_dir / "watches"
    wdir.mkdir(parents=True, exist_ok=True)
    pending_w = wdir / "pending_nopid.json"
    pending_w.write_text(json.dumps({"state": "pending"}), encoding="utf-8")
    os.utime(pending_w, (old_ts, old_ts))

    inboxes = InboxStore(state_dir, run_dir)
    await inboxes.push("trim-all", kind="progress", summary="old")
    (inboxes.root / "bad.meta.json").write_text("{broken", encoding="utf-8")
    assert "trim-all" in inboxes.known_channels()
    ev_path = inboxes.events_path("trim-all")
    row = json.loads(ev_path.read_text(encoding="utf-8").strip())
    row["ts"] = old_ts
    ev_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    dry = run_gc(state_dir, run_dir, max_age_days=0, trim_inbox_days=1, dry_run=True, now=now)
    assert zero_lock.stat().st_size == 0
    assert int(zero_lock.stat().st_mtime) == int(old_ts)
    assert dry["skippedActive"] >= 2  # corrupt.json + pending_nopid.json

    run_gc(state_dir, run_dir, max_age_days=0, trim_inbox_days=1, dry_run=False, now=now)
    assert pending_w.exists()
    assert (rdir / "corrupt.json").exists()
    assert zero_lock.stat().st_size == 0

    # Full inbox trim emptied jsonl but preserved high-watermark seq=1 -> next push gets seq=2!
    remaining, high = inboxes.read("trim-all")
    assert remaining == [] and high == 1
    nxt = await inboxes.push("trim-all", kind="milestone", summary="after-empty-trim")
    assert nxt["seq"] == 2


def test_hydrogen_review_cli_regressions(tmp_path, monkeypatch, capsys):
    state_dir = tmp_path / "state"
    # Whitespace --as / --scope rejected (exit 2); --external rejects env-only CPR_AGENT for mail send
    monkeypatch.setenv("CPR_AGENT", "env-only")
    assert cli.main(["--home", str(tmp_path / "h"), "--state-dir", str(state_dir), "--as", "   ", "mail", "check"]) == 2
    capsys.readouterr()
    assert cli.main(["--home", str(tmp_path / "h"), "--state-dir", str(state_dir), "mail", "check", "--scope", ""]) == 2
    capsys.readouterr()
    assert cli.main([
        "--home", str(tmp_path / "h"), "--state-dir", str(state_dir),
        "--external", "mail", "send", "--scope", "edge", "--to", "lead", "--new", "--subject", "No explicit actor",
    ]) == 1
    capsys.readouterr()

    # Oversized inbox push maps to exit 2
    assert cli.main([
        "--home", str(tmp_path / "h"), "--state-dir", str(state_dir),
        "inbox", "push", "--as", "lead", "--channel", "ch", "--kind", "k", "--summary", "s",
        "--payload-json", json.dumps({"x": "z" * (MAX_INBOX_EVENT_BYTES + 10)}),
    ]) == 2
    capsys.readouterr()



@pytest.mark.parametrize("limit", ["--max-age-days", "--trim-inbox-days"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1"])
def test_gc_rejects_invalid_days_without_touching_files(tmp_path, capsys, limit, value):
    state = tmp_path / "state"
    inboxes = InboxStore(state, tmp_path / "bell")
    asyncio.run(inboxes.push("coord", kind="done", summary="keep"))
    receipt = state / "receipts" / "receipt.json"
    receipt.parent.mkdir()
    receipt.write_text('{"state":"succeeded"}', encoding="utf-8")
    paths = [receipt, inboxes.events_path("coord"), inboxes.meta_path("coord")]
    before = {path: path.read_bytes() for path in paths}
    kwargs = {"max_age_days": 0, "trim_inbox_days": 0}
    kwargs[limit[2:].replace("-", "_")] = float(value)
    with pytest.raises(ConfigUsageError, match="finite and nonnegative"):
        run_gc(state, tmp_path / "bell", **kwargs)
    assert cli.main(["--state-dir", str(state), "gc", f"{limit}={value}"]) == 2
    assert limit in json.loads(capsys.readouterr().err)["error"]
    assert {path: path.read_bytes() for path in paths} == before


async def test_gc_preserves_contended_commit_lock(tmp_path):
    cursors = CursorStore(tmp_path, tmp_path / "run")
    async with cursors.lease("reader") as lease_id:
        before = cursors.load("reader")
        token = cursors.stage_commit(
            tmp_path, "reader", lease_id, before, {**before, "inboxes": {"coord": {"lastSeq": 1}}},
        )
    record = tmp_path / "commits" / f"{token}.json"
    lock_path = record.with_suffix(".lock")
    with FileLock(lock_path):
        inode = lock_path.stat().st_ino
        apply = asyncio.create_task(cursors.apply_commit(tmp_path, token))
        await asyncio.sleep(0.05)
        assert not apply.done()
        result = run_gc(tmp_path, tmp_path / "run", max_age_days=0, now=time.time() + 1)
        assert result["commitsFilesRemoved"] == 0 and result["skippedActive"] == 1
        assert lock_path.stat().st_ino == inode and record.is_file()
    assert (await asyncio.wait_for(apply, timeout=2))["committed"] is True
    result = run_gc(tmp_path, tmp_path / "run", max_age_days=0, now=time.time() + 1)
    assert result["commitsFilesRemoved"] == 1 and not record.exists()
    assert lock_path.stat().st_ino == inode


def test_gc_rechecks_receipt_age_under_lock(tmp_path, monkeypatch):
    from contextlib import contextmanager

    receipt = tmp_path / "receipts" / "receipt.json"
    receipt.parent.mkdir()
    receipt.write_text('{"state":"succeeded"}', encoding="utf-8")
    cutoff = time.time() - 300
    os.utime(receipt, (cutoff - 1, cutoff - 1))
    real_lock = gc_mod._cleanup_lock

    @contextmanager
    def refresh_before_lock(path, **kwargs):
        with FileLock(path):
            os.utime(receipt, (cutoff + 1, cutoff + 1))
        with real_lock(path, **kwargs) as free:
            yield free

    monkeypatch.setattr(gc_mod, "_cleanup_lock", refresh_before_lock)
    result = run_gc(tmp_path, tmp_path / "run", max_age_days=0, now=cutoff)
    assert result["receiptsFilesRemoved"] == 0
    assert receipt.is_file() and receipt.with_suffix(".lock").is_file()


@pytest.mark.parametrize("tail", [b'{"id":', b'{"subject":"\xf0\x9f', b""])
async def test_mail_append_and_ack_survive_truncated_jsonl(tmp_path, tail):
    store = MailStore(tmp_path)
    for subject in ["first", "second", "third"]:
        result = await store.send(sender="writer", to=["reader"], allow_new=True, subject=subject)
        if subject == "first":
            messages = store.messages_path(None)
            original = messages.read_bytes()
            messages.write_bytes(original + tail if tail else original.rstrip(b"\n"))
            assert result["message"]["id"] == "m-1"
    assert [store.read_mail(mail_id=f"m-{seq}")["message"]["subject"] for seq in (1, 2, 3)] == [
        "first", "second", "third",
    ]
    assert result["message"]["id"] == "m-3"

    await store.ack(reader="reader", mail_id="m-1")
    acks = store.acks_path(None)
    original = acks.read_bytes()
    acks.write_bytes(original + tail if tail else original.rstrip(b"\n"))
    await store.ack(reader="reader", mail_id="m-2")
    assert [ack["reader"] for ack in store.read_mail(mail_id="m-2")["acks"]] == ["reader"]
