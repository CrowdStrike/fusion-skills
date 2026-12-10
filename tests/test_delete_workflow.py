"""
Tests for skills/deployment/scripts/delete_workflow.py.

The script deletes Fusion workflow definitions by ID or exact name via the
Workflows delete API (``delete_definitions``). The FalconPy client is mocked —
no network, no credentials. Covers arg parsing, name→ID resolution, ID
de-duplication, the confirmation gate, and the delete envelope handling.
"""

import json
from unittest.mock import MagicMock

import pytest

import delete_workflow as dw
from conftest import READ_TIMEOUT


def _client(defs=None, delete_body=None):
    """MagicMock client: search_definitions returns defs, delete returns body."""
    client = MagicMock()
    defs = defs or []
    client.search_definitions.side_effect = [
        {"body": {"resources": defs, "meta": {"pagination": {"total": len(defs)}}}},
        {"body": {"resources": []}},
    ]
    client.delete_definitions.return_value = {
        "body": delete_body or {"resources": [], "errors": []}
    }
    return client


# --------------------------------------------------------------------------
# resolve_names_to_ids
# --------------------------------------------------------------------------

def test_resolve_names_maps_and_flags_missing(monkeypatch):
    client = _client([
        {"id": "id-1", "name": "Alpha"},
        {"id": "id-2", "name": "Beta"},
    ])
    monkeypatch.setattr(dw, "get_client", lambda: client)
    id_map, missing = dw.resolve_names_to_ids(["Alpha", "Gamma"])
    assert id_map == {"Alpha": ["id-1"]}
    assert missing == ["Gamma"]


def test_resolve_names_requires_exact_case(monkeypatch):
    # "probe" must not delete "Probe": a case-only match may be a different workflow.
    client = _client([
        {"id": "id-1", "name": "Probe"},
        {"id": "id-2", "name": "probe"},
    ])
    monkeypatch.setattr(dw, "get_client", lambda: client)
    id_map, missing = dw.resolve_names_to_ids(["probe", "PROBE"])
    assert id_map == {"probe": ["id-2"]}
    assert missing == ["PROBE"]


# --------------------------------------------------------------------------
# _gather_ids — de-dup across --id and --name
# --------------------------------------------------------------------------

def test_gather_ids_dedups_id_and_name(monkeypatch):
    client = _client([{"id": "id-1", "name": "Alpha"}])
    monkeypatch.setattr(dw, "get_client", lambda: client)
    parsed = _parse(["--id", "id-1", "--name", "Alpha"])
    ids, missing = dw._gather_ids(parsed)
    assert ids == ["id-1"]        # id-1 from --id and from name 'Alpha' collapsed
    assert missing == []


def _parse(argv):
    """Parse args the way main() does (argparse is built inline in main)."""
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", action="append")
    parser.add_argument("--name", action="append")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


# --------------------------------------------------------------------------
# delete_definitions
# --------------------------------------------------------------------------

def test_delete_definitions_success(monkeypatch):
    client = _client(delete_body={"resources": ["id-1", "id-2"], "errors": []})
    monkeypatch.setattr(dw, "get_client", lambda: client)
    ok, msg, resources, _ = dw.delete_definitions(["id-1", "id-2"])
    assert ok is True
    assert msg == "OK"
    assert resources == ["id-1", "id-2"]
    assert client.delete_definitions.call_args.kwargs["ids"] == ["id-1", "id-2"]


def test_delete_definitions_reports_errors(monkeypatch):
    client = _client(delete_body={"resources": [], "errors": [{"message": "nope"}]})
    monkeypatch.setattr(dw, "get_client", lambda: client)
    ok, msg, _, _ = dw.delete_definitions(["id-x"])
    assert ok is False
    assert "nope" in msg


def test_delete_definitions_reports_error_status(monkeypatch):
    """A 403 with an empty errors array is a failure, not a silent success."""
    client = _client()
    client.delete_definitions.return_value = {
        "status_code": 403, "body": {"resources": [], "errors": []}
    }
    monkeypatch.setattr(dw, "get_client", lambda: client)
    ok, msg, _, _ = dw.delete_definitions(["id-x"])
    assert ok is False
    assert "403" in msg


def test_delete_definitions_handles_exception(monkeypatch):
    client = MagicMock()
    client.delete_definitions.side_effect = ConnectionError("down")
    monkeypatch.setattr(dw, "get_client", lambda: client)
    ok, msg, _, _ = dw.delete_definitions(["id-x"])
    assert ok is False
    assert "down" in msg


# --------------------------------------------------------------------------
# main — end to end (confirmation suppressed via env)
# --------------------------------------------------------------------------

def test_main_json_reports_what_the_api_deleted(monkeypatch, capsys):
    # The API confirms only id-1; the JSON must report that, not echo the request.
    client = _client(delete_body={"resources": ["id-1"], "errors": []})
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--id", "id-1", "--id", "id-2",
                                     "--json", "--yes"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["requested"] == ["id-1", "id-2"]
    assert out["deleted"] == ["id-1"]
    assert out["success"] is True


def test_main_json_without_yes_refuses_to_delete(monkeypatch, capsys):
    """--json can't prompt, so it must not become a confirmation bypass."""
    client = _client([{"id": "id-1", "name": "Contain Host"}])
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--name", "Contain Host", "--json"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 1
    client.delete_definitions.assert_not_called()
    assert "--yes" in capsys.readouterr().out


def test_main_list_api_error_is_reported_not_missing(monkeypatch, capsys):
    client = MagicMock()
    client.search_definitions.return_value = {
        "status_code": 401, "body": {"errors": [{"message": "access denied"}]},
    }
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setenv("FUSION_SKILLS_SUPPRESS_CONFIRM", "1")
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--name", "X"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 1
    assert "access denied" in capsys.readouterr().err
    client.delete_definitions.assert_not_called()


def test_main_reports_actual_deleted_count_not_request_size(monkeypatch, capsys):
    # The non-JSON output reports what the API confirmed, not the request size.
    client = _client(delete_body={"resources": [], "errors": []})
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setenv("FUSION_SKILLS_SUPPRESS_CONFIRM", "1")
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--id", "id-1", "--id", "id-2"])
    dw.main()
    out = capsys.readouterr().out
    assert "Deleted 0 workflow definition(s)." in out
    assert "confirmed 0 of 2" in out


def test_delete_definitions_failure_reports_nothing_deleted(monkeypatch):
    """The API echoes every requested ID in resources even when it deleted none."""
    client = MagicMock()
    client.delete_definitions.return_value = {
        "status_code": 404,
        "body": {"resources": ["id-live", "id-stale"],
                 "errors": [{"message": "definition with id id-stale not found"}]},
    }
    monkeypatch.setattr(dw, "get_client", lambda: client)
    ok, msg, deleted, _ = dw.delete_definitions(["id-live", "id-stale"])
    assert ok is False
    assert deleted == []
    assert "not found" in msg


def test_main_stale_id_in_batch_retries_each_and_reports_which_went(monkeypatch, capsys):
    """One stale ID fails the whole batch, so the script retries per ID."""
    def delete(ids):
        if ids == ["id-stale"] or len(ids) > 1:
            return {"status_code": 404, "body": {
                "resources": ids,
                "errors": [{"code": 404, "message": "definition with id id-stale not found"}]}}
        return {"status_code": 200, "body": {"resources": ids, "errors": []}}
    client = MagicMock()
    client.delete_definitions.side_effect = lambda ids: delete(ids)
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--id", "id-live", "--id", "id-stale",
                                     "--json", "--yes"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["deleted"] == ["id-live"]
    assert [f["id"] for f in out["failed"]] == ["id-stale"]
    assert out["success"] is False


@pytest.mark.parametrize("status,error", [
    (403, {"code": 403, "message": "access denied"}),
    (429, {"code": 429, "message": "rate limit exceeded"}),
])
def test_main_non_not_found_batch_error_is_reported_once(monkeypatch, capsys, status, error):
    """Auth and rate-limit errors would fail per ID too, so there is no retry."""
    client = MagicMock()
    client.delete_definitions.return_value = {
        "status_code": status, "body": {"resources": [], "errors": [error]}}
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setenv("FUSION_SKILLS_SUPPRESS_CONFIRM", "1")
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--id", "id-1", "--id", "id-2", "--id", "id-3"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 1
    assert client.delete_definitions.call_count == 1
    assert capsys.readouterr().err.count("DELETE FAILED") == 1


def test_delete_each_counts_only_confirmed_ids(monkeypatch):
    """A 200 with empty resources is not a confirmed delete."""
    client = MagicMock()
    client.delete_definitions.side_effect = [
        {"status_code": 200, "body": {"resources": ["id-1"], "errors": []}},
        {"status_code": 200, "body": {"resources": [], "errors": []}},
    ]
    monkeypatch.setattr(dw, "get_client", lambda: client)
    deleted, failures, unknown = dw.delete_each(["id-1", "id-2"])
    assert deleted == ["id-1"]
    assert failures == []
    assert unknown == []


def test_main_errors_without_selector(monkeypatch):
    monkeypatch.setattr("sys.argv", ["delete_workflow.py"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 2


def test_main_exits_1_when_nothing_resolves(monkeypatch):
    client = _client([])   # no definitions -> name resolves to nothing
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--name", "Ghost", "--json", "--yes"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 1


def test_main_confirmation_suppressed_by_env(monkeypatch):
    client = _client(delete_body={"resources": ["id-1"], "errors": []})
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setenv("FUSION_SKILLS_SUPPRESS_CONFIRM", "1")
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--id", "id-1"])
    # The env var suppresses the input() prompt; the non-JSON success path
    # returns normally (no SystemExit) after deleting. input() must never be
    # called — a real prompt in a test would hang.
    monkeypatch.setattr("builtins.input", lambda *_a: pytest.fail("prompted despite suppression"))
    dw.main()
    assert client.delete_definitions.call_args.kwargs["ids"] == ["id-1"]


# --------------------------------------------------------------------------
# timeouts — the delete may have gone through, so the outcome is unknown
# --------------------------------------------------------------------------

def test_delete_definitions_raises_on_timeout(monkeypatch):
    client = MagicMock()
    client.delete_definitions.return_value = READ_TIMEOUT
    monkeypatch.setattr(dw, "get_client", lambda: client)
    with pytest.raises(dw.RequestTimedOut):
        dw.delete_definitions(["id-1"])


def test_main_timeout_reports_unknown_and_does_not_retry(monkeypatch, capsys):
    client = MagicMock()
    client.delete_definitions.return_value = READ_TIMEOUT
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--id", "id-1", "--id", "id-2",
                                     "--json", "--yes"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["unknown"] == ["id-1", "id-2"]
    assert out["failed"] == [] and out["deleted"] == []
    assert out["success"] is False
    assert "may or may not be deleted" in out["message"]
    assert "query_workflows.py" in out["message"]
    # A blind per-ID retry could double-delete or mask the real state.
    assert client.delete_definitions.call_count == 1


def test_main_timeout_during_per_id_retry_keeps_confirmed_deletes(monkeypatch, capsys):
    """After a stale-ID batch failure, one per-ID delete times out: the others still count."""
    def delete(ids):
        if len(ids) > 1 or ids == ["id-stale"]:
            return {"status_code": 404, "body": {"resources": ids, "errors": [
                {"code": 404, "message": "definition with id id-stale not found"}]}}
        if ids == ["id-slow"]:
            return READ_TIMEOUT
        return {"status_code": 200, "body": {"resources": ids, "errors": []}}
    client = MagicMock()
    client.delete_definitions.side_effect = lambda ids: delete(ids)
    monkeypatch.setattr(dw, "get_client", lambda: client)
    monkeypatch.setattr("sys.argv", ["delete_workflow.py", "--id", "id-live", "--id", "id-slow",
                                     "--id", "id-stale", "--yes"])
    with pytest.raises(SystemExit) as exc:
        dw.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Deleted 1 workflow definition(s)" in captured.out
    assert "DELETE FAILED for id-stale" in captured.err
    assert "DELETE UNKNOWN" in captured.err and "id-slow" in captured.err
    assert "DELETE FAILED for id-slow" not in captured.err
