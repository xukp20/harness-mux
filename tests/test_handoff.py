import argparse
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harness_mux import handoff as h
from harness_mux.config import ConfigUsageError
from harness_mux.mail import MailStore

SOURCE = {"node": "worker-a", "harness": "codex", "sessionId": "t-17", "turnId": "u-2"}
SUMMARY = {"goal": "核对文件", "done": ["写入"], "git": {"commit": "base"}}
POSIX = pytest.mark.skipif(not h.supported(), reason="requires secure handles")


def document():
    doc = h.prepare("H-17", SOURCE, SUMMARY)
    doc["refs"] = [dict(node="worker-a", path="proof", size=3, sha256=hashlib.sha256(b"abc").hexdigest())]
    return doc


def test_canonical_utf8_and_duplicate_keys():
    doc = document()
    assert h.loads(h.dumps(doc).encode()) == doc
    assert h.dumps(doc) == h.dumps(dict(reversed(list(doc.items()))))
    assert "核对文件" in h.dumps(doc)
    assert doc["open"] == doc["next"] == []
    with pytest.raises(ConfigUsageError):
        h.loads(h.dumps(doc).replace('"size":3', '"size":1,"size":3'))
    with pytest.raises(ConfigUsageError):
        h.loads(b"\xff")


@pytest.mark.parametrize("channel,limit", [("body", 65536), ("mail", 81920), ("inbox", 16384)])
def test_real_utf8_limits(channel, limit):
    value = {"body": "汉" * ((limit - 11) // 3)}
    value["body"] += "a" * (limit - len(h.check_size(value, channel=channel).encode()))
    assert len(h.check_size(value, channel=channel).encode()) == limit
    value["body"] += "汉"
    with pytest.raises(ConfigUsageError):
        h.check_size(value, channel=channel)


@pytest.mark.parametrize("bad", ["", ".", "..", "/file", "//host/a", "a/", "a//b", "a/../b", "a/./b",
                                 "C:dir", "C:/win", "file:ads", "aux.ini", "NUL", "Com¹.txt", "lpt9",
                                 "con .txt", "a.", "b ", "b\\c", "a\0", "a\x1b", "a\u202e"])
def test_unsafe_names(bad):
    doc = document()
    doc["refs"][0]["path"] = bad
    with pytest.raises(h.UnsafePath):
        h.normalize(doc)


@pytest.mark.parametrize("patch", [{"size": True}, {"size": -1}, {"sha256": "A" * 64}, {"node": "other"},
                                  {"exportId": "1" * 32}, {"expiresAt": 27}, {"command": "run"}])
def test_strict_reference(patch):
    doc = document()
    doc["refs"][0].update(patch)
    with pytest.raises(ConfigUsageError):
        h.normalize(doc)


def test_schema_and_collisions():
    doc = document()
    ref = doc["refs"][0]
    for patch in ({"schema": "hmux.handoff/2"}, {"exec": []}, {"next": "run"}, {"refs": [ref] * 9},
                  {"refs": [ref, dict(ref, path="Proof")]},
                  {"refs": [dict(ref, path="é"), dict(ref, path="e\u0301")]}):
        with pytest.raises(ConfigUsageError):
            h.normalize(dict(doc, **patch))


@POSIX
async def test_cli_no_staging_and_local_status(tmp_path):
    parser = argparse.ArgumentParser()
    h.add_parser(parser.add_subparsers())
    registry = SimpleNamespace(local_node_id="worker-a", is_local_name=lambda node: node is None)
    summary = tmp_path / "brief"
    summary.write_text(json.dumps(SUMMARY))
    proof = tmp_path / "proof"
    proof.write_bytes(b"abc")
    args = parser.parse_args(["handoff", "prepare", "--id", "H-17", "--source", "codex:t-17", "--turn", "u-2",
                              "--root", str(tmp_path), "--file", "proof", "--summary-file", str(summary)])
    result = await h.run(args, registry=registry, state_dir=tmp_path / "state")
    assert result == document()
    assert not (tmp_path / "state").exists()
    summary.write_text(h.dumps(result), encoding="utf-8")
    verify_args = parser.parse_args(["handoff", "verify", "--input", str(summary), "--root", str(tmp_path),
                                     "--git-commit", "other"])
    for expected in ("verified", "mismatch", "missing"):
        check = await h.run(verify_args, registry=registry)
        assert check["warnings"] == ["gitBaselineDiffers"]
        assert check["refs"][0]["status"] == expected
        if expected == "verified":
            proof.write_bytes(b"xyz")
        elif expected == "mismatch":
            proof.unlink()


async def test_external_explicit_identity_before_writes():
    args = SimpleNamespace(handoff_command="prepare", stage_for_fetch=True, external=True)
    with pytest.raises(ConfigUsageError, match="explicit"):
        await h.run(args)


def test_no_secure_handles(monkeypatch, tmp_path):
    monkeypatch.setattr(h, "supported", lambda: False)
    assert h.verify(document(), tmp_path)["refs"][0]["status"] == "unavailable"


@POSIX
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "parent", "mount"])
def test_non_regular_or_external(tmp_path, monkeypatch, kind):
    root = tmp_path / "root"
    root.mkdir()
    proof = root / "proof"
    outside = tmp_path / "outside"
    outside.write_bytes(b"abc")
    doc = document()
    if kind == "parent":
        proof.symlink_to(tmp_path)
        doc["refs"][0]["path"] = "proof/outside"
    elif kind == "hardlink":
        os.link(outside, proof)
    elif kind == "symlink":
        proof.symlink_to(outside)
    elif kind == "fifo":
        os.mkfifo(proof)
    else:
        proof.write_bytes(b"abc")
        monkeypatch.setattr(h, "_mount", lambda fd: fd)
    assert h.verify(doc, root)["refs"][0]["status"] == "unsafe"


@POSIX
@pytest.mark.parametrize("kind", ["parent", "leaf", "modify"])
def test_swap_during_read(tmp_path, monkeypatch, kind):
    folder = tmp_path / "dir"
    folder.mkdir()
    proof = folder / "proof"
    proof.write_bytes(b"abc")
    doc = document()
    doc["refs"][0]["path"] = "dir/proof"
    read = os.read

    def swap(fd, n):
        data = read(fd, n)
        if data:
            if kind == "modify":
                proof.write_bytes(b"longer")
            else:
                path = folder if kind == "parent" else proof
                path.rename(tmp_path / "old")
                path.symlink_to(tmp_path / "old")
        return data

    monkeypatch.setattr(os, "read", swap)
    assert h.verify(doc, tmp_path)["refs"][0]["status"] == "changed"


async def test_mail_deduplicates_after_failed_notification(tmp_path):
    store = MailStore(tmp_path)
    notify = AsyncMock(side_effect=OSError("offline"))
    kwargs = dict(sender="alice", scope="review", to=["bob"], allow_new=True, subject="H-17",
                  request_id="H-17", body=h.dumps(document()), notify_inbox="review",
                  inbox_store=SimpleNamespace(push=notify))
    first, second = await store.send(**kwargs), await store.send(**kwargs)
    assert "warning" in first and second["deduplicated"]
    assert first["message"] == second["message"]
    assert h.loads(first["message"]["body"]) == document()
    notify.assert_awaited_once()
    assert "refs" not in notify.call_args.kwargs["payload"]


async def test_cli_fetch_requires_explicit_ref_and_reports_failure(tmp_path, monkeypatch):
    from harness_mux import handoff_transfer

    parser = argparse.ArgumentParser()
    h.add_parser(parser.add_subparsers())
    registry = SimpleNamespace(is_local_name=lambda node: node is None)
    ref_file = tmp_path / "H.json"
    doc = document()
    doc["refs"][0].update(exportId="e" * 32, expiresAt=1)
    ref_file.write_text(h.dumps(doc), encoding="utf-8")
    args = parser.parse_args(["handoff", "fetch", "--input", str(ref_file), "--ref-index", "-1",
                              "--from-node", "lab-a", "--dest", str(tmp_path)])
    receive = AsyncMock(return_value={"status": "expired"})
    monkeypatch.setattr(handoff_transfer, "fetch", receive)
    with pytest.raises(ConfigUsageError):
        await h.run(args, registry=registry)
    args.ref_index = 0
    result = await h.run(args, registry=registry)
    assert result["status"] == "incomplete" and result["refs"][0]["status"] == "expired"
    receive.assert_awaited_once_with(registry, "lab-a", doc["refs"][0], str(tmp_path), name=None)
