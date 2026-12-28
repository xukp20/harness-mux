"""Promotion checks must reject stale, unrelated or partially successful runs."""
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location("promote", Path(__file__).parents[1] / "scripts/promote.py")
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
HEAD, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40


def pull():
    return dict(head=dict(repo=dict(full_name=p.REPO), ref="dev", sha=HEAD),
                base=dict(repo=dict(full_name=p.REPO), ref="main", sha=BASE),
                state="open", number=1, html_url="example", mergeable=True, mergeable_state="clean")


@pytest.mark.parametrize("side,changes", [
    ("head", {"ref": "feature"}), ("head", {"ref": "Dev"}), ("head", {"sha": BASE}),
    ("head", {"repo": None}), ("head", {"repo": {"full_name": "fork/harness-mux"}}),
    ("base", {"ref": "dev"}), ("base", {"repo": {"full_name": "other/harness-mux"}}),
])
def test_wrong_source(side, changes):
    pr = pull()
    pr[side].update(changes)
    with pytest.raises(p.Stop):
        p.check_source(pr, HEAD)


def run():
    return dict(event="push", head_branch="dev", head_sha=HEAD, head_repository=dict(full_name=p.REPO),
                path=".github/workflows/ci.yml", id=123, status="completed", conclusion="success", html_url="example")


def jobs():
    return [{"name": name, "conclusion": "success"} for name in p.JOBS]


@pytest.mark.parametrize("change", [
    {"event": "pull_request"}, {"event": "workflow_dispatch"}, {"head_sha": BASE},
    {"head_branch": "main"}, {"head_repository": {"full_name": "fork/harness-mux"}},
    {"path": "other"}, {"conclusion": "cancelled"}, {"conclusion": "failure"},
])
def test_no_substitute_for_dev_push(monkeypatch, change):
    monkeypatch.setattr(p, "api", Mock(return_value={"workflow_runs": [{**run(), **change}]}))
    with pytest.raises(p.Stop):
        p.check_ci("dev", HEAD)


@pytest.mark.parametrize("outcome", ["skipped", "failure", None, "missing", "duplicate"])
def test_green_workflow_requires_all_platforms(monkeypatch, outcome):
    matrix = jobs()
    if outcome == "missing":
        matrix.pop()
    elif outcome == "duplicate":
        matrix.append(matrix[0])
    else:
        matrix[0]["conclusion"] = outcome
    monkeypatch.setattr(p, "api", Mock(side_effect=[{"workflow_runs": [run()]}, {"jobs": matrix}]))
    with pytest.raises(p.Stop):
        p.check_ci("dev", HEAD)


def test_wait_and_validate(monkeypatch):
    api = Mock(side_effect=[{"workflow_runs": []}, {"workflow_runs": [dict(run(), status="queued")]},
                            {"workflow_runs": [run()]}, {"jobs": jobs()}])
    monkeypatch.setattr(p, "api", api)
    assert not p.check_ci("dev", HEAD)
    assert not p.check_ci("dev", HEAD)
    assert p.check_ci("dev", HEAD)
    assert f"event=push&branch=dev&head_sha={HEAD}" in api.call_args_list[0].args[0]


def test_rules_must_include_source_gate(monkeypatch):
    required = [{"context": name, "integration_id": 15368} for name in p.JOBS]
    rules = [{"type": "pull_request"}, {"type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": True, "required_status_checks": required,
    }}]
    monkeypatch.setattr(p, "api", Mock(return_value=rules))
    with pytest.raises(p.Stop):
        p.check_rules()
    required.append({"context": p.GATE, "integration_id": 15368})
    p.check_rules()


def test_remote_moved(monkeypatch):
    monkeypatch.setattr(p, "tip", lambda branch: BASE)
    with pytest.raises(p.Stop):
        p.verify_dev(HEAD, 0)


@pytest.mark.parametrize("existing", [False, True])
def test_create_or_reuse_and_pin_merge(monkeypatch, existing):
    monkeypatch.setattr(p, "tip", lambda branch: BASE if branch == "main" else HEAD)
    monkeypatch.setattr(p, "check_rules", Mock())
    ci = Mock(return_value=True)
    monkeypatch.setattr(p, "check_ci", ci)
    monkeypatch.setattr(p, "command", lambda *args: json.dumps({
        "headRefOid": HEAD, "statusCheckRollup": [dict(job, status="COMPLETED", conclusion="SUCCESS")
                                                  for job in jobs() + [{"name": p.GATE}]]}))
    api = Mock(side_effect=[{"status": "ahead"}, [pull()] if existing else [],
                            *([] if existing else [pull()]), pull(), {"merged": True, "sha": MERGE}])
    monkeypatch.setattr(p, "api", api)
    p.promote(HEAD, "title", "body", 0)
    api.assert_called_with("pulls/1/merge", "PUT", sha=HEAD, merge_method="merge")
    assert [call.args for call in ci.call_args_list] == [("dev", HEAD), ("main", MERGE)]


def test_default_does_not_write(monkeypatch):
    monkeypatch.setattr(p.sys, "argv", ["promote.py"])
    monkeypatch.setattr(p, "command", Mock(side_effect=["dev", "", HEAD]))
    monkeypatch.setattr(p, "verify_dev", Mock())
    monkeypatch.setattr(p, "promote", Mock())
    p.main()
    p.promote.assert_not_called()


def test_guard_matches_ci_configuration():
    import yaml

    workflows = Path(__file__).parents[1] / ".github/workflows"
    matrix = yaml.safe_load((workflows / "ci.yml").read_text())["jobs"]["test"]
    axes = matrix["strategy"]["matrix"]
    assert {
        matrix["name"].replace("${{ matrix.os }}", platform).replace("${{ matrix.python-version }}", version)
        for platform in axes["os"] for version in axes["python-version"]
    } == p.JOBS
    gate = yaml.safe_load((workflows / "promote.yml").read_text())["jobs"]["verify"]
    assert gate["name"] == p.GATE and "if" not in gate


def test_real_event_fields_and_no_write(monkeypatch, tmp_path):
    path = tmp_path / "payload.json"
    path.write_text(json.dumps({"pull_request": pull()}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REPOSITORY", p.REPO)
    monkeypatch.setattr(p.sys, "argv", ["promote.py", "--check-pr"])
    monkeypatch.setattr(p, "verify_dev", Mock())
    monkeypatch.setattr(p, "promote", Mock())
    p.main()
    assert p.verify_dev.call_args.args[0] == HEAD
    p.promote.assert_not_called()


def test_failed_pr_check_stops_before_merge(monkeypatch):
    monkeypatch.setattr(p, "tip", lambda branch: BASE)
    monkeypatch.setattr(p, "check_rules", Mock())
    monkeypatch.setattr(p, "command", lambda *a: json.dumps({"headRefOid": HEAD, "statusCheckRollup": [
        dict(name=p.GATE, status="COMPLETED", conclusion="SKIPPED")]}))
    api = Mock(side_effect=[{"status": "ahead"}, [pull()], pull()])
    monkeypatch.setattr(p, "api", api)
    with pytest.raises(p.Stop, match="skipped"):
        p.promote(HEAD, "title", "body", 0)
    assert all(len(call.args) == 1 for call in api.call_args_list)
