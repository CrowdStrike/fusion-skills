"""Tests for import_workflows.py — input expansion, name extraction,
duplicate checking, single-file import, and the main import flow."""

import json
from unittest.mock import MagicMock

import pytest

import import_workflows
from conftest import READ_TIMEOUT


class TestExpandInputs:
    """Test path expansion into a flat, de-duplicated file list."""

    def test_plain_files_pass_through(self, tmp_path):
        a = tmp_path / "a.yaml"
        b = tmp_path / "b.yaml"
        a.write_text("name: A\n")
        b.write_text("name: B\n")
        result = import_workflows.expand_inputs([str(a), str(b)])
        assert result == [str(a), str(b)]

    def test_directory_expands_to_yaml_files(self, tmp_path):
        (tmp_path / "one.yaml").write_text("name: One\n")
        (tmp_path / "two.yml").write_text("name: Two\n")
        (tmp_path / "ignore.txt").write_text("not yaml\n")
        result = import_workflows.expand_inputs([str(tmp_path)])
        basenames = sorted(__import__("os").path.basename(f) for f in result)
        assert basenames == ["one.yaml", "two.yml"]

    def test_deduplicates_keeping_first_occurrence_order(self, tmp_path):
        a = tmp_path / "a.yaml"
        b = tmp_path / "b.yaml"
        a.write_text("name: A\n")
        b.write_text("name: B\n")
        result = import_workflows.expand_inputs([str(b), str(a), str(b)])
        assert result == [str(b), str(a)]

    def test_empty_directory_warns_and_yields_nothing(self, tmp_path, capsys):
        result = import_workflows.expand_inputs([str(tmp_path)])
        assert result == []
        assert "No *.yaml/*.yml files found" in capsys.readouterr().err


class TestExtractNameFromYaml:
    """Test YAML name extraction (import_workflows has its own copy)."""

    def test_extracts_name(self, tmp_path):
        f = tmp_path / "wf.yaml"
        f.write_text("# Header\nname: Import Test\ntrigger:\n  type: On demand\n")
        assert import_workflows.extract_name_from_yaml(str(f)) == "Import Test"

    def test_extracts_quoted_name(self, tmp_path):
        f = tmp_path / "wf.yaml"
        f.write_text("name: 'Quoted Name'\n")
        assert import_workflows.extract_name_from_yaml(str(f)) == "Quoted Name"

    def test_returns_none_without_name(self, tmp_path):
        f = tmp_path / "wf.yaml"
        f.write_text("# Header\ntrigger:\n  type: On demand\n")
        assert import_workflows.extract_name_from_yaml(str(f)) is None

    def test_ignores_trailing_comment(self, tmp_path):
        """A trailing comment must not leak into the name and dodge the dup check."""
        f = tmp_path / "wf.yaml"
        f.write_text('name: "Existing" # owner note\n')
        assert import_workflows.extract_name_from_yaml(str(f)) == "Existing"

    def test_ignores_nested_name_keys(self, tmp_path):
        """Only the top-level name counts, not a trigger's or action's name."""
        f = tmp_path / "wf.yaml"
        f.write_text("trigger:\n  name: On demand\nname: Top Level\n")
        assert import_workflows.extract_name_from_yaml(str(f)) == "Top Level"

    def test_returns_none_for_invalid_yaml(self, tmp_path):
        f = tmp_path / "wf.yaml"
        f.write_text("name: [unclosed\n")
        assert import_workflows.extract_name_from_yaml(str(f)) is None

    def test_returns_none_for_non_mapping(self, tmp_path):
        f = tmp_path / "wf.yaml"
        f.write_text("- just\n- a list\n")
        assert import_workflows.extract_name_from_yaml(str(f)) is None

    def test_returns_none_for_missing_file(self, tmp_path):
        assert import_workflows.extract_name_from_yaml(str(tmp_path / "nope.yaml")) is None


class TestCheckDuplicate:
    """Test duplicate name checking."""

    def test_finds_duplicate(self):
        existing = import_workflows.index_by_name([{"id": "abc123", "name": "My Workflow"}])
        assert [d["id"] for d in import_workflows.check_duplicate("My Workflow", existing)] == ["abc123"]

    def test_case_insensitive(self):
        existing = import_workflows.index_by_name([{"id": "abc123", "name": "My Workflow"}])
        assert [d["id"] for d in import_workflows.check_duplicate("MY WORKFLOW", existing)] == ["abc123"]

    def test_no_duplicate(self):
        existing = import_workflows.index_by_name([{"id": "xyz", "name": "Other Workflow"}])
        assert import_workflows.check_duplicate("New Workflow", existing) == []

    def test_index_keeps_every_same_name_definition(self):
        existing = import_workflows.index_by_name([
            {"id": "a", "name": "Dup"}, {"id": "b", "name": "Dup"}, {"id": "c", "name": "Other"},
        ])
        assert [d["id"] for d in existing["dup"]] == ["a", "b"]


class TestImportFile:
    """Test single-file import against a mocked FalconPy client."""

    def test_success_returns_id(self, monkeypatch):
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "status_code": 200,
            "body": {"resources": [{"id": "def_9999"}], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        ok, msg, wf_id = import_workflows.import_file("wf.yaml")
        assert ok is True
        assert msg == "OK"
        assert wf_id == "def_9999"

    def test_api_errors_reported(self, monkeypatch):
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "status_code": 400,
            "body": {"resources": [], "errors": [{"message": "bad definition"}]},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        ok, msg, wf_id = import_workflows.import_file("wf.yaml")
        assert ok is False
        assert msg == "bad definition"
        assert wf_id is None

    def test_empty_resources_is_failure(self, monkeypatch):
        # A 200 with no resources means nothing was created — must be a failure,
        # not a silent success with a null ID.
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "status_code": 200,
            "body": {"resources": [], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        ok, msg, wf_id = import_workflows.import_file("wf.yaml")
        assert ok is False
        assert wf_id is None
        assert "no definition ID" in msg

    def test_server_error_status_is_failure(self, monkeypatch):
        # A 500 with no explicit errors array must still be treated as a failure.
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "status_code": 500,
            "body": {"resources": [], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        ok, msg, wf_id = import_workflows.import_file("wf.yaml")
        assert ok is False
        assert wf_id is None
        assert "500" in msg

    def test_exception_is_caught(self, monkeypatch):
        def boom():
            raise ConnectionError("network down")

        monkeypatch.setattr(import_workflows, "get_client", boom)
        ok, msg, wf_id = import_workflows.import_file("wf.yaml")
        assert ok is False
        assert "network down" in msg
        assert wf_id is None


class TestIsEnabledNow:
    """--replace re-reads enabled just before each delete."""

    @pytest.mark.parametrize("resp,expected", [
        ({"status_code": 200, "body": {"resources": [{"id": "x", "enabled": True}], "errors": []}}, True),
        ({"status_code": 200, "body": {"resources": [{"id": "x", "enabled": False}], "errors": []}}, False),
        ({"status_code": 200, "body": {"resources": [], "errors": []}}, False),  # already gone
        ({"status_code": 403, "body": {"resources": [], "errors": [{"message": "denied"}]}}, True),
    ])
    def test_reads_current_state_and_fails_closed(self, monkeypatch, resp, expected):
        mock_client = MagicMock()
        mock_client.search_definitions.return_value = resp
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        assert import_workflows.is_enabled_now("x") is expected
        assert mock_client.search_definitions.call_args.kwargs["filter"] == "id:'x'"

    def test_transport_error_counts_as_enabled(self, monkeypatch):
        def boom():
            raise ConnectionError("down")
        monkeypatch.setattr(import_workflows, "get_client", boom)
        assert import_workflows.is_enabled_now("x") is True


class TestImportSingleFile:
    """Test the per-file orchestration helper."""

    @pytest.fixture(autouse=True)
    def _export_backup(self, monkeypatch):
        # --replace exports each definition, checks for a draft, and re-reads
        # its enabled flag before deleting it; never hit the API.
        monkeypatch.setattr(
            import_workflows, "export_definition",
            lambda wf_id, sanitize=True: f"name: My Workflow\n# backup of {wf_id}\n",
        )
        monkeypatch.setattr(import_workflows, "export_draft", lambda wf_id: None)
        monkeypatch.setattr(import_workflows, "is_enabled_now", lambda wf_id: False)

    def test_missing_file_with_skip_validate_fails_without_raising(self, tmp_path, monkeypatch):
        # Regression: with --skip-validate, a missing file used to raise
        # FileNotFoundError from the duplicate check and abort the whole batch.
        mock_client = MagicMock()
        mock_client.import_definition.side_effect = FileNotFoundError("No such file")
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(tmp_path / "nope.yaml"), {}, skip_validate=True
        )
        assert basename == "nope.yaml"
        assert status == "IMPORT FAILED"
        assert wf_id is None

    def test_duplicate_is_skipped(self, tmp_path, monkeypatch):
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "abc123", "name": "My Workflow"}]}
        # get_client should never be called for a duplicate.
        monkeypatch.setattr(import_workflows, "get_client", lambda: (_ for _ in ()).throw(AssertionError))
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True
        )
        assert status == "DUPLICATE"
        assert wf_id is None

    def test_imported_when_not_duplicate(self, tmp_path, monkeypatch):
        f = tmp_path / "wf.yaml"
        f.write_text("name: Fresh Workflow\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "body": {"resources": [{"id": "new_1"}], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), {}, skip_validate=True
        )
        assert status == "IMPORTED"
        assert wf_id == "new_1"

    def test_empty_resources_does_not_report_imported(self, tmp_path, monkeypatch):
        # Regression: a 200 with no resources must NOT be reported as IMPORTED
        # with a null ID (the original false-positive bug).
        f = tmp_path / "wf.yaml"
        f.write_text("name: Ghost Workflow\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "status_code": 200,
            "body": {"resources": [], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), {}, skip_validate=True
        )
        assert status == "IMPORT FAILED"
        assert wf_id is None

    def test_server_error_prints_do_not_retry_guidance(self, tmp_path, monkeypatch, capsys):
        # A 500 must surface an explicit "server-side, do not retry" message so
        # the caller stops instead of looping.
        f = tmp_path / "wf.yaml"
        f.write_text("name: Doomed Workflow\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "status_code": 500,
            "body": {"resources": [], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), {}, skip_validate=True
        )
        assert status == "IMPORT FAILED"
        out = capsys.readouterr().out
        assert "server-side" in out
        assert "not retry" in out.lower() or "do not retry" in out.lower()

    def test_validation_failure_skips_import(self, tmp_path, monkeypatch):
        # When validation fails, the API import must never be attempted.
        f = tmp_path / "wf.yaml"
        f.write_text("name: Invalid Workflow\n")
        monkeypatch.setattr(
            import_workflows, "validate_file",
            lambda _fp: (False, ["structural error: missing trigger"])
        )
        monkeypatch.setattr(
            import_workflows, "get_client",
            lambda: (_ for _ in ()).throw(AssertionError("import must not run"))
        )
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), {}, skip_validate=False
        )
        assert status == "VALIDATION FAILED"
        assert wf_id is None

    def test_replace_deletes_then_imports(self, tmp_path, monkeypatch):
        """--replace on an existing name: delete the old definition, then import
        the corrected YAML under the same name (iterate in place)."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_id"}], "errors": []}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "IMPORTED"
        assert wf_id == "new_id"
        assert mock_client.delete_definitions.call_args.kwargs["ids"] == ["old_id"]

    def test_replace_refuses_enabled_definition(self, tmp_path, monkeypatch, capsys):
        """An enabled definition may be someone's production workflow."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow", "enabled": True}]}
        monkeypatch.setattr(import_workflows, "get_client",
                            lambda: (_ for _ in ()).throw(AssertionError("must not delete or import")))
        _, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "REFUSED (ENABLED)" and wf_id is None
        assert "--force-enabled" in capsys.readouterr().out

    def test_replace_rechecks_enabled_just_before_deleting(self, tmp_path, monkeypatch, capsys):
        """The duplicate index is a snapshot from before the batch. A definition
        released since then must not be deleted without --force-enabled."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow", "enabled": False}]}
        monkeypatch.setattr(import_workflows, "is_enabled_now", lambda wf_id: True)
        mock_client = MagicMock()
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, _ = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "REFUSED (ENABLED)"
        mock_client.delete_definitions.assert_not_called()
        mock_client.import_definition.assert_not_called()
        assert "--force-enabled" in capsys.readouterr().out

    def test_replace_refuses_definition_with_a_differing_draft(self, tmp_path, monkeypatch, capsys):
        """The backup is the published version, so deleting would lose the draft."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        monkeypatch.setattr(import_workflows, "export_draft", lambda wf_id: "name: My Workflow\n# draft\n")
        mock_client = MagicMock()
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, _ = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "REFUSED (DRAFT)"
        mock_client.delete_definitions.assert_not_called()
        out = capsys.readouterr().out
        assert "--draft" in out and "--discard-draft" in out

    @pytest.mark.parametrize("draft,discard", [
        ("name: My Workflow\n# backup of old_id\n", False),  # draft matches published
        ("name: My Workflow\n# draft\n", True),               # differs, discard allowed
    ])
    def test_replace_proceeds_when_draft_is_safe_to_lose(self, tmp_path, monkeypatch, draft, discard):
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        monkeypatch.setattr(import_workflows, "export_draft", lambda wf_id: draft)
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_id"}], "errors": []}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True, discard_draft=discard
        )
        assert status == "IMPORTED" and wf_id == "new_id"

    def test_replace_force_enabled_replaces_with_raw_backup(self, tmp_path, monkeypatch):
        """--force-enabled replaces it, and the backup keeps recipients and config IDs."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow", "enabled": True}]}
        sanitize_args = []
        monkeypatch.setattr(import_workflows, "export_definition",
                            lambda wf_id, sanitize=True: sanitize_args.append(sanitize) or "name: x\n")
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_id"}], "errors": []}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True, force_enabled=True
        )
        assert status == "IMPORTED" and wf_id == "new_id"
        assert sanitize_args == [False]

    def test_replace_restores_old_definition_when_import_fails(self, tmp_path, monkeypatch, capsys):
        """If the import fails after the delete, re-import the exported backup so
        the previous version can be recovered."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        imported = []

        def fake_import(data_file):
            with open(data_file, encoding="utf-8") as fh:
                imported.append(fh.read())
            if len(imported) == 1:
                return {"status_code": 500, "body": {"resources": [], "errors": [
                    {"message": "Internal Server Error: trace-id='abc'"}]}}
            return {"body": {"resources": [{"id": "restored_id"}], "errors": []}}

        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.side_effect = fake_import
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "IMPORT FAILED"
        assert wf_id is None
        assert imported[1] == "name: My Workflow\n# backup of old_id\n"
        assert existing["my workflow"] == [{"id": "restored_id", "name": "My Workflow"}]
        out = capsys.readouterr().out
        assert "RESTORED previous version" in out and "new ID: restored_id" in out

    def test_replace_keeps_backup_file_when_restore_fails(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.return_value = {
            "status_code": 500, "body": {"resources": [], "errors": [{"message": "boom"}]}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        import_workflows._import_single_file(str(f), existing, skip_validate=True, replace=True)
        out = capsys.readouterr().out
        assert "RESTORE FAILED" in out
        backup_path = out.split("backup saved at ", 1)[1].split()[0]
        with open(backup_path, encoding="utf-8") as fh:
            assert "backup of old_id" in fh.read()

    def test_replace_aborts_if_backup_export_fails(self, tmp_path, monkeypatch):
        """No backup means no safe way back, so don't delete."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}

        def failing_export(_wf_id, sanitize=True):
            raise RuntimeError("Export failed (status 403)")

        monkeypatch.setattr(import_workflows, "export_definition", failing_export)
        mock_client = MagicMock()
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "REPLACE FAILED"
        mock_client.delete_definitions.assert_not_called()
        mock_client.import_definition.assert_not_called()

    def test_replace_aborts_if_delete_fails(self, tmp_path, monkeypatch):
        """If the delete step fails, do not import (would create a duplicate)."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": [], "errors": [{"message": "nope"}]}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "REPLACE FAILED"
        assert wf_id is None
        mock_client.import_definition.assert_not_called()

    def test_replace_partial_delete_restores_what_it_deleted(self, tmp_path, monkeypatch, capsys):
        """Two copies: the first delete succeeds, the second fails. The first copy
        must be put back rather than lost, and nothing new is imported."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = import_workflows.index_by_name([
            {"id": "old_1", "name": "My Workflow"}, {"id": "old_2", "name": "My Workflow"},
        ])
        imported = []

        def fake_import(data_file):
            with open(data_file, encoding="utf-8") as fh:
                imported.append(fh.read())
            return {"body": {"resources": [{"id": "restored_1"}], "errors": []}}

        mock_client = MagicMock()
        mock_client.delete_definitions.side_effect = [
            {"body": {"resources": ["old_1"], "errors": []}},
            {"status_code": 403, "body": {"resources": [], "errors": [{"message": "denied"}]}},
        ]
        mock_client.import_definition.side_effect = fake_import
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "REPLACE FAILED"
        assert wf_id is None
        # Only old_1's backup is re-imported: old_2 was never deleted, and the
        # replacement YAML is not imported on top of a half-finished replace.
        assert imported == ["name: My Workflow\n# backup of old_1\n"]
        out = capsys.readouterr().out
        assert "RESTORED previous version" in out and "new ID: restored_1" in out
        next_file = tmp_path / "next.yaml"
        next_file.write_text("name: My Workflow\n")
        exported = []
        monkeypatch.setattr(import_workflows, "export_definition",
                            lambda wf_id, sanitize=True: exported.append(wf_id) or "name: My Workflow\n")
        mock_client.delete_definitions.side_effect = None
        mock_client.delete_definitions.return_value = {"body": {"resources": [], "errors": []}}
        import_workflows._import_single_file(str(next_file), existing, skip_validate=True, replace=True)
        assert exported == ["old_2", "restored_1"]

    def test_replace_partial_delete_keeps_backup_when_restore_fails(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = import_workflows.index_by_name([
            {"id": "old_1", "name": "My Workflow"}, {"id": "old_2", "name": "My Workflow"},
        ])
        mock_client = MagicMock()
        mock_client.delete_definitions.side_effect = [
            {"body": {"resources": ["old_1"], "errors": []}},
            {"body": {"resources": [], "errors": [{"message": "denied"}]}},
        ]
        mock_client.import_definition.return_value = {
            "status_code": 500, "body": {"resources": [], "errors": [{"message": "boom"}]}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        import_workflows._import_single_file(str(f), existing, skip_validate=True, replace=True)
        assert existing["my workflow"] == [{"id": "old_2", "name": "My Workflow"}]
        out = capsys.readouterr().out
        backup_path = out.split("backup saved at ", 1)[1].split()[0]
        with open(backup_path, encoding="utf-8") as fh:
            assert "backup of old_1" in fh.read()

    def test_restored_definition_is_reported_as_disabled(self, tmp_path, monkeypatch, capsys):
        """A restore is a new import: new ID, not enabled, so say what to do."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.side_effect = [
            {"status_code": 400, "body": {"resources": [], "errors": [{"message": "bad"}]}},
            {"body": {"resources": [{"id": "restored_id"}], "errors": []}},
        ]
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        import_workflows._import_single_file(str(f), existing, skip_validate=True, replace=True)
        out = capsys.readouterr().out
        assert "restored_id" in out and "not enabled" in out
        assert "old_id" in out  # the ID that no longer exists is named

    def test_replace_success_says_new_id_is_not_enabled(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_id"}], "errors": []}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        import_workflows._import_single_file(str(f), existing, skip_validate=True, replace=True)
        out = capsys.readouterr().out
        assert "replaces old_id" in out and "not enabled" in out

    def test_plain_import_has_no_replace_note(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_id"}], "errors": []}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        import_workflows._import_single_file(str(f), {}, skip_validate=True, replace=True)
        out = capsys.readouterr().out
        assert "Imported — ID: new_id" in out
        assert "replaces" not in out

    def test_replace_validates_before_deleting(self, tmp_path, monkeypatch):
        """A replacement that fails validation must leave the existing definition alone."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        monkeypatch.setattr(
            import_workflows, "validate_file",
            lambda _fp: (False, ["structural error: missing trigger"])
        )
        mock_client = MagicMock()
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=False, replace=True
        )
        assert status == "VALIDATION FAILED"
        mock_client.delete_definitions.assert_not_called()
        mock_client.import_definition.assert_not_called()

    def test_replace_aborts_if_delete_returns_error_status(self, tmp_path, monkeypatch):
        """A 403 with an empty errors array is still a failed delete."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {
            "status_code": 403, "body": {"resources": [], "errors": []}
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        basename, status, wf_id = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "REPLACE FAILED"
        mock_client.import_definition.assert_not_called()

    def test_replace_deletes_every_exact_name_copy(self, tmp_path, monkeypatch):
        """Two same-name definitions in the CID: --replace must delete both, or
        the run ends with two definitions while reporting IMPORTED."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        existing = import_workflows.index_by_name([
            {"id": "old_1", "name": "My Workflow"}, {"id": "old_2", "name": "My Workflow"},
        ])
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": [], "errors": []}}
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_id"}], "errors": []}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, _ = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "IMPORTED"
        deleted = [c.kwargs["ids"] for c in mock_client.delete_definitions.call_args_list]
        assert deleted == [["old_1"], ["old_2"]]

    def test_replace_refuses_case_only_match(self, tmp_path, monkeypatch):
        """A name differing only in case may be an unrelated workflow — never delete it."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: Contain Host\n")
        existing = import_workflows.index_by_name([{"id": "other", "name": "contain host"}])
        mock_client = MagicMock()
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, _ = import_workflows._import_single_file(
            str(f), existing, skip_validate=True, replace=True
        )
        assert status == "DUPLICATE"
        mock_client.delete_definitions.assert_not_called()
        mock_client.import_definition.assert_not_called()

    def test_same_name_twice_in_one_batch(self, tmp_path, monkeypatch):
        """The second file with a name imported earlier in the batch is a duplicate,
        even when the CID started empty."""
        a = tmp_path / "a.yaml"
        b = tmp_path / "b.yaml"
        a.write_text("name: Same\n")
        b.write_text("name: Same\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_1"}], "errors": []}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        existing = {}
        first = import_workflows._import_single_file(str(a), existing, skip_validate=True)
        second = import_workflows._import_single_file(str(b), existing, skip_validate=True)
        assert first[1] == "IMPORTED"
        assert second[1] == "DUPLICATE"
        assert mock_client.import_definition.call_count == 1


class TestImportTimeouts:
    """A timed-out import or delete may have taken effect, so nothing acts on a guess."""

    @pytest.fixture(autouse=True)
    def _export_backup(self, monkeypatch):
        monkeypatch.setattr(
            import_workflows, "export_definition",
            lambda wf_id, sanitize=True: f"name: My Workflow\n# backup of {wf_id}\n",
        )
        monkeypatch.setattr(import_workflows, "export_draft", lambda wf_id: None)
        monkeypatch.setattr(import_workflows, "is_enabled_now", lambda wf_id: False)

    @staticmethod
    def _wf(tmp_path):
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        return str(f)

    def test_import_file_raises_on_timeout(self, monkeypatch):
        mock_client = MagicMock()
        mock_client.import_definition.return_value = READ_TIMEOUT
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        with pytest.raises(import_workflows.RequestTimedOut):
            import_workflows.import_file("wf.yaml")

    def test_import_timeout_is_unknown_and_says_to_check(self, tmp_path, monkeypatch, capsys):
        mock_client = MagicMock()
        mock_client.import_definition.return_value = READ_TIMEOUT
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, wf_id = import_workflows._import_single_file(
            self._wf(tmp_path), {}, skip_validate=True)
        assert (status, wf_id) == ("IMPORT UNKNOWN", None)
        out = capsys.readouterr().out
        assert "may or may not have been created" in out
        assert 'query_workflows.py --check-name "My Workflow"' in out
        # Not the 500 "server-side error, report the trace_id" advice.
        assert "server-side error" not in out

    def test_replace_import_timeout_does_not_restore_and_keeps_backup(self, tmp_path, monkeypatch,
                                                                       capsys):
        """Restoring after an import that may have landed could leave two copies."""
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.return_value = READ_TIMEOUT
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, _ = import_workflows._import_single_file(
            self._wf(tmp_path), existing, skip_validate=True, replace=True)
        assert status == "IMPORT UNKNOWN"
        assert mock_client.import_definition.call_count == 1
        out = capsys.readouterr().out
        assert "RESTORED previous version" not in out and "NOT RESTORED: old_id" in out
        backup_path = out.split("re-import its backup from ", 1)[1].split()[0]
        with open(backup_path, encoding="utf-8") as fh:
            assert "backup of old_id" in fh.read()

    def test_replace_delete_timeout_stops_before_importing(self, tmp_path, monkeypatch, capsys):
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = READ_TIMEOUT
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, wf_id = import_workflows._import_single_file(
            self._wf(tmp_path), existing, skip_validate=True, replace=True)
        assert (status, wf_id) == ("REPLACE UNKNOWN", None)
        mock_client.import_definition.assert_not_called()
        out = capsys.readouterr().out
        assert "may or may not still exist" in out
        backup_path = out.split("Its export is saved at ", 1)[1].split()[0]
        with open(backup_path, encoding="utf-8") as fh:
            assert "backup of old_id" in fh.read()

    def test_restore_timeout_keeps_backup_and_says_unknown(self, tmp_path, monkeypatch, capsys):
        existing = {"my workflow": [{"id": "old_id", "name": "My Workflow"}]}
        mock_client = MagicMock()
        mock_client.delete_definitions.return_value = {"body": {"resources": ["old_id"], "errors": []}}
        mock_client.import_definition.side_effect = [
            {"status_code": 400, "body": {"resources": [], "errors": [{"message": "bad trigger"}]}},
            READ_TIMEOUT,
        ]
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        _, status, _ = import_workflows._import_single_file(
            self._wf(tmp_path), existing, skip_validate=True, replace=True)
        assert status == "IMPORT FAILED"
        out = capsys.readouterr().out
        assert "RESTORE UNKNOWN" in out
        backup_path = out.split("re-importing the backup at ", 1)[1].split()[0]
        with open(backup_path, encoding="utf-8") as fh:
            assert "backup of old_id" in fh.read()
        # The restore's outcome is unknown, so its ID isn't indexed as present.
        assert "my workflow" not in existing

    def test_json_reports_unknown_status_with_reason_and_exits_1(self, tmp_path, monkeypatch, capsys):
        mock_client = MagicMock()
        mock_client.import_definition.return_value = READ_TIMEOUT
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        monkeypatch.setattr("sys.argv", ["import_workflows.py", "--json", "--skip-validate",
                                         "--skip-duplicate-check", self._wf(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 1
        [entry] = json.loads(capsys.readouterr().out)
        assert entry["status"] == "IMPORT UNKNOWN"
        assert entry["definition_id"] is None
        assert "query_workflows.py --check-name" in entry["message"]


class TestMain:
    """Test the CLI main flow end-to-end with mocks."""

    def test_json_stdout_is_separate_from_human_diagnostics(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / "sample.yaml"
        f.write_text("name: Example\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {"body": {"resources": [{"id": "new_id"}]}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        monkeypatch.setattr("sys.argv", ["import_workflows.py", "--json", "--skip-validate",
                                       "--skip-duplicate-check", str(f)])
        import_workflows.main()
        out = capsys.readouterr()
        assert json.loads(out.out) == [{"file": "sample.yaml", "status": "IMPORTED", "definition_id": "new_id"}]
        assert "Imported" in out.err

    def test_json_reports_a_failed_import_and_exits_nonzero(self, tmp_path, monkeypatch, capsys):
        """verify-workflows.sh reads this output; a failure must still be one JSON
        document on stdout, with no definition ID, and a non-zero exit."""
        f = tmp_path / "sample.yaml"
        f.write_text("name: Example\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "status_code": 400, "body": {"resources": [], "errors": [{"message": "bad trigger"}]}}
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        monkeypatch.setattr("sys.argv", ["import_workflows.py", "--json", "--skip-validate",
                                       "--skip-duplicate-check", str(f)])
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 1
        out = capsys.readouterr()
        assert json.loads(out.out) == [{"file": "sample.yaml", "status": "IMPORT FAILED", "definition_id": None}]
        assert "bad trigger" in out.err

    def test_json_refusal_has_its_own_status_and_reason(self, tmp_path, monkeypatch, capsys):
        """A refused --replace is not a plain duplicate, and --json says why."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: Live WF\n")
        monkeypatch.setattr(import_workflows, "fetch_all_definitions",
                            lambda: [{"name": "Live WF", "id": "live_1", "enabled": True}])
        monkeypatch.setattr("sys.argv", ["import_workflows.py", "--replace", "--json",
                                       "--skip-validate", str(f)])
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 1
        out = capsys.readouterr()
        [entry] = json.loads(out.out)
        assert entry["status"] == "REFUSED (ENABLED)"
        assert "--force-enabled" in entry["message"]
        assert "Not replaced (1)" in out.err

    def test_no_files_exits_1(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["import_workflows.py", "/nope/*.yaml"])
        # expand_inputs will pass through the literal path (not a dir), so patch it empty.
        monkeypatch.setattr(import_workflows, "expand_inputs", lambda paths: [])
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 1

    def test_successful_import_flow(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / "wf.yaml"
        f.write_text("name: Flow WF\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "body": {"resources": [{"id": "flow_1"}], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        monkeypatch.setattr(import_workflows, "fetch_all_definitions", lambda: [])
        monkeypatch.setattr(
            "sys.argv",
            ["import_workflows.py", "--skip-validate", str(f)],
        )
        # No duplicates and no failures -> no SystemExit raised.
        import_workflows.main()
        out = capsys.readouterr().out
        assert "flow_1" in out
        assert "Imported" in out

    def test_skip_validate_warns(self, tmp_path, monkeypatch, capsys):
        # --skip-validate must print a loud warning so it is not used casually
        # to bypass validation (the cause of opaque API 500s).
        f = tmp_path / "wf.yaml"
        f.write_text("name: Warn WF\n")
        mock_client = MagicMock()
        mock_client.import_definition.return_value = {
            "body": {"resources": [{"id": "warn_1"}], "errors": []},
        }
        monkeypatch.setattr(import_workflows, "get_client", lambda: mock_client)
        monkeypatch.setattr(import_workflows, "fetch_all_definitions", lambda: [])
        monkeypatch.setattr(
            "sys.argv", ["import_workflows.py", "--skip-validate", str(f)]
        )
        import_workflows.main()
        err = capsys.readouterr().err
        assert "--skip-validate" in err
        assert "500" in err

    def test_duplicate_causes_exit_1(self, tmp_path, monkeypatch):
        f = tmp_path / "wf.yaml"
        f.write_text("name: Dup WF\n")
        monkeypatch.setattr(
            import_workflows,
            "fetch_all_definitions",
            lambda: [{"name": "Dup WF", "id": "existing_1"}],
        )
        monkeypatch.setattr(
            "sys.argv",
            ["import_workflows.py", "--skip-validate", str(f)],
        )
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 1

    def test_fetch_failure_fails_closed(self, tmp_path, monkeypatch, capsys):
        """If the duplicate check can't list definitions, nothing is imported."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")

        def boom():
            raise ConnectionError("network down")

        monkeypatch.setattr(import_workflows, "fetch_all_definitions", boom)
        monkeypatch.setattr(
            import_workflows, "get_client",
            lambda: (_ for _ in ()).throw(AssertionError("import must not run"))
        )
        monkeypatch.setattr("sys.argv", ["import_workflows.py", str(f)])
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "network down" in err
        assert "--skip-duplicate-check" in err

    @pytest.mark.parametrize("flag", ["--force-enabled", "--discard-draft"])
    def test_replace_only_flags_without_replace_are_rejected(self, tmp_path, monkeypatch, flag):
        f = tmp_path / "wf.yaml"
        f.write_text("name: X\n")
        monkeypatch.setattr("sys.argv", ["import_workflows.py", flag, str(f)])
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 2

    def test_replace_with_skip_duplicate_check_is_rejected(self, tmp_path, monkeypatch):
        """--replace can't find what to replace without the duplicate check."""
        f = tmp_path / "wf.yaml"
        f.write_text("name: My Workflow\n")
        monkeypatch.setattr(
            "sys.argv",
            ["import_workflows.py", "--replace", "--skip-duplicate-check", str(f)],
        )
        with pytest.raises(SystemExit) as exc:
            import_workflows.main()
        assert exc.value.code == 2
