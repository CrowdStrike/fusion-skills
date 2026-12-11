"""scripts/live-response-outcomes.sh builds valid workflows and gates its cases correctly.

The script drives real Falcon APIs through scripts/python.sh. These tests copy it
into a scratch repo whose python.sh is a stub: it saves each workflow the script
validates, prints the lines the script parses (import ID, execution ID, a final
status), and never touches the network. The saved workflows are then checked with
the real validate.py.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

import validate

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "live-response-outcomes.sh"

FAILURE_CASES = ["contain-failure", "contain-branch-failure", "contain-node-check-failure"]
HOST_CASES = ["contain-success", "contain-branch-success", "contain-after-failure",
              "contain-node-check-success"]

STUB = """#!/usr/bin/env bash
# Stand-in for scripts/python.sh: record the call, fake the output the script parses.
echo "$*" >> "$STUB_LOG"
case "$1" in
  */validate.py) cp "$2" "$SAVED/$(basename "$2")"; echo "All files passed validation." ;;
  */import_workflows.py) echo "    Imported — ID: 0123456789abcdef0123456789abcdef" ;;
  */release_workflow.py) echo "  Released" ;;
  */trigger_workflow.py) echo "  Execution ID: fedcba9876543210fedcba9876543210" ;;
  */get_execution_results.py) echo '{"status": "Completed", "activities": []}' ;;
  */delete_workflow.py) echo "deleted" ;;
esac
"""


def _run(tmp_path, cases, **env_extra):
    """Run the script with a stubbed python.sh. Returns (result, saved dir, call log)."""
    (tmp_path / "scripts").mkdir()
    shutil.copy2(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    stub = tmp_path / "scripts" / "python.sh"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    saved = tmp_path / "saved"
    saved.mkdir()
    log = tmp_path / "calls.log"
    env = {k: v for k, v in os.environ.items()
           if k not in ("TEST_DEVICE_ID", "OKTA_CONFIG_ID", "TEST_OKTA_USER")}
    env.update(SAVED=str(saved), STUB_LOG=str(log), OUT_DIR=str(tmp_path / "out"),
               CASES=" ".join(cases), **env_extra)
    result = subprocess.run(["bash", str(tmp_path / "scripts" / SCRIPT.name)], cwd=tmp_path,
                            env=env, capture_output=True, text=True, check=False, timeout=60)
    calls = log.read_text().splitlines() if log.exists() else []
    return result, saved, calls


def _errors(path):
    return [i for i in validate.structural_check(str(path)) if i.startswith("ERROR")]


def test_every_case_builds_a_workflow_that_passes_validation(tmp_path):
    result, saved, _ = _run(tmp_path, FAILURE_CASES + HOST_CASES + ["okta-revoke-success", "okta-revoke-failure"],
                            TEST_DEVICE_ID="49687d9ca9534170a93914222ecbb969",
                            OKTA_CONFIG_ID="eb10334fb31b47adb217c195a05d9197",
                            TEST_OKTA_USER="00u1asj676eRowJx1698")
    assert result.returncode == 0, result.stdout + result.stderr
    workflows = sorted(saved.glob("*.yaml"))
    assert len(workflows) == 9, [w.name for w in workflows]
    for wf in workflows:
        assert _errors(wf) == [], (wf.name, _errors(wf))


@pytest.mark.parametrize("case", FAILURE_CASES)
def test_failure_cases_run_without_a_test_host(tmp_path, case):
    result, saved, calls = _run(tmp_path, [case])
    assert result.returncode == 0, result.stdout + result.stderr
    (wf,) = saved.glob("*.yaml")
    text = wf.read_text()
    assert "0000000000000000000000000000dead" in text
    # Every device_id in a failure case is the nonexistent one, so nothing real is contained.
    ids = {line.split(":", 1)[1].strip() for line in text.splitlines()
           if line.strip().startswith("device_id:")}
    assert ids == {"0000000000000000000000000000dead"}
    assert any("delete_workflow.py" in c for c in calls), "the workflow should be deleted afterwards"


@pytest.mark.parametrize("case", HOST_CASES)
def test_host_cases_refuse_to_start_without_test_device_id(tmp_path, case):
    result, saved, calls = _run(tmp_path, [case])
    assert result.returncode != 0
    assert "Set TEST_DEVICE_ID" in result.stderr
    assert calls == [] and not list(saved.glob("*.yaml"))


def test_every_contain_case_lifts_containment_on_every_branch(tmp_path):
    result, saved, _ = _run(tmp_path, HOST_CASES, TEST_DEVICE_ID="49687d9ca9534170a93914222ecbb969")
    assert result.returncode == 0, result.stdout + result.stderr
    for wf in saved.glob("*.yaml"):
        actions = yaml.safe_load(wf.read_text())["actions"]
        real = [k for k, a in actions.items()
                if a["id"] == "bec9fbeb4999d207937854fd56088107"
                and a["properties"]["device_id"] == "49687d9ca9534170a93914222ecbb969"]
        lifts = [k for k, a in actions.items() if a["id"] == "7de24e850dcfbb0de34471b5ef9b79a0"]
        assert real and lifts, wf.name
        # Each branch that follows a real containment ends in a Lift Containment action.
        for name, a in actions.items():
            if not a.get("next") and a["id"] != "7de24e850dcfbb0de34471b5ef9b79a0":
                pytest.fail(f"{wf.name}: {name} ends a branch without lifting containment")


def test_node_check_filters_on_the_action_node(tmp_path):
    result, saved, _ = _run(tmp_path, ["contain-node-check-failure"])
    assert result.returncode == 0, result.stdout + result.stderr
    (wf,) = saved.glob("*.yaml")
    assert "e.SourceNodeID == 'Act'" in wf.read_text()


def test_a_run_with_no_final_status_keeps_its_workflow(tmp_path):
    stub_status = "In progress"
    (tmp_path / "scripts").mkdir()
    shutil.copy2(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    stub = tmp_path / "scripts" / "python.sh"
    stub.write_text(STUB.replace('"status": "Completed"', f'"status": "{stub_status}"'))
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "saved").mkdir()
    log = tmp_path / "calls.log"
    env = dict(os.environ, SAVED=str(tmp_path / "saved"), STUB_LOG=str(log),
               OUT_DIR=str(tmp_path / "out"), CASES="contain-failure", WAIT_SECONDS="0")
    result = subprocess.run(["bash", str(tmp_path / "scripts" / SCRIPT.name)], cwd=tmp_path,
                            env=env, capture_output=True, text=True, check=False, timeout=60)
    assert "KEPT workflow" in result.stdout
    assert "fedcba9876543210fedcba9876543210" in result.stdout
    assert not any("delete_workflow.py" in c for c in log.read_text().splitlines())
