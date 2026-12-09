"""Tests for create_lookup.py."""

import json
import sys

import pytest

import create_lookup


class TestValidateFile:
    """The local file only has to exist; the remote name decides the type."""

    def test_file_not_found(self):
        ok, msg = create_lookup.validate_file("/nonexistent/file.csv")
        assert not ok
        assert "not found" in msg.lower()

    def test_existing_file_passes_whatever_its_extension(self, tmp_path):
        f = tmp_path / "export.tmp"
        f.write_text("a,b\n1,2\n")
        ok, _msg = create_lookup.validate_file(str(f))
        assert ok


class TestValidateRemoteName:
    """The remote name is checked against the API's rules before upload."""

    @pytest.mark.parametrize("name", ["blocklist.csv", "users.json", "Mixed_Case-1.csv"])
    def test_accepts_csv_and_json(self, name):
        ok, _msg = create_lookup.validate_remote_name(name)
        assert ok

    @pytest.mark.parametrize("name", ["notes.txt", "BLOCKLIST.CSV", "blocklist", "data.xlsx"])
    def test_rejects_other_extensions(self, name):
        ok, msg = create_lookup.validate_remote_name(name)
        assert not ok
        assert ".csv or .json" in msg

    @pytest.mark.parametrize("name", ["cs_feed.csv", "CS_LOOKUPS_x.csv", "aid_map.csv",
                                      "ffc_rules.json", "Platform_list.csv"])
    def test_rejects_reserved_prefixes(self, name):
        ok, msg = create_lookup.validate_remote_name(name)
        assert not ok
        assert "reserved prefix" in msg

    def test_rejects_a_path(self):
        ok, msg = create_lookup.validate_remote_name("dir/blocklist.csv")
        assert not ok
        assert "path" in msg


class TestCreateLookup:
    """Test create API call handling."""

    def test_successful_create(self, tmp_path, monkeypatch, fake_credentials):
        f = tmp_path / "test.csv"
        f.write_text("a,b\n1,2\n")
        mock_client = type("Mock", (), {
            "create_lookup_file": lambda self, **kw: {
                "status_code": 200,
                "body": {"errors": []},
            }
        })()
        monkeypatch.setattr(create_lookup, "get_ngsiem_client", lambda: mock_client)
        success, msg = create_lookup.create_lookup(str(f))
        assert success
        assert "created" in msg.lower()

    def test_failed_create_with_error_message(self, tmp_path, monkeypatch, fake_credentials):
        f = tmp_path / "test.csv"
        f.write_text("a,b\n1,2\n")
        mock_client = type("Mock", (), {
            "create_lookup_file": lambda self, **kw: {
                "status_code": 409,
                "body": {"errors": [{"message": "File already exists"}]},
            }
        })()
        monkeypatch.setattr(create_lookup, "get_ngsiem_client", lambda: mock_client)
        success, msg = create_lookup.create_lookup(str(f))
        assert not success
        assert "already exists" in msg.lower()

    def test_failed_create_bad_status(self, tmp_path, monkeypatch, fake_credentials):
        f = tmp_path / "test.csv"
        f.write_text("a,b\n1,2\n")
        mock_client = type("Mock", (), {
            "create_lookup_file": lambda self, **kw: {
                "status_code": 500,
                "body": {"errors": []},
            }
        })()
        monkeypatch.setattr(create_lookup, "get_ngsiem_client", lambda: mock_client)
        success, msg = create_lookup.create_lookup(str(f))
        assert not success
        assert "500" in msg

    def test_default_filename_from_path(self, tmp_path, monkeypatch, fake_credentials):
        f = tmp_path / "blocklist.csv"
        f.write_text("a,b\n1,2\n")
        captured = {}

        def _create(self, **kw):
            captured.update(kw)
            return {"status_code": 200, "body": {"errors": []}}

        mock_client = type("Mock", (), {"create_lookup_file": _create})()
        monkeypatch.setattr(create_lookup, "get_ngsiem_client", lambda: mock_client)
        create_lookup.create_lookup(str(f))
        assert captured["filename"] == "blocklist.csv"

    @pytest.mark.parametrize("kwargs, expected", [({}, "all"), ({"search_domain": "falcon"}, "falcon")])
    def test_sends_filename_and_search_domain(self, tmp_path, monkeypatch, fake_credentials,
                                              kwargs, expected):
        f = tmp_path / "data.csv"
        f.write_text("a,b\n1,2\n")
        captured = {}

        def _create(self, **kw):
            captured.update(kw)
            return {"status_code": 201, "body": {"errors": []}}

        mock_client = type("Mock", (), {"create_lookup_file": _create})()
        monkeypatch.setattr(create_lookup, "get_ngsiem_client", lambda: mock_client)
        success, _msg = create_lookup.create_lookup(str(f), filename="remote.csv", **kwargs)
        assert success
        assert captured["filename"] == "remote.csv"
        # match() finds a lookup only in the repository the query runs in, so
        # the repository is always sent explicitly ("all" unless asked).
        assert captured["search_domain"] == expected


class TestMain:
    """Test the CLI entry point."""

    def test_main_missing_file_exits(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["create_lookup.py", "--file", "/nope/x.csv", "--json"])
        with pytest.raises(SystemExit) as exc:
            create_lookup.main()
        assert exc.value.code == 1
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is False
        assert "not found" in out["error"].lower()

    def test_main_success_json(self, tmp_path, monkeypatch, fake_credentials, capsys):
        f = tmp_path / "data.csv"
        f.write_text("a,b\n1,2\n")
        mock_client = type("Mock", (), {
            "create_lookup_file": lambda self, **kw: {
                "status_code": 200,
                "body": {"errors": []},
            }
        })()
        monkeypatch.setattr(create_lookup, "get_ngsiem_client", lambda: mock_client)
        monkeypatch.setattr(sys, "argv", ["create_lookup.py", "--file", str(f), "--json"])
        create_lookup.main()
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is True
        assert out["filename"] == "data.csv"

    def test_main_failure_exits(self, tmp_path, monkeypatch, fake_credentials, capsys):
        f = tmp_path / "data.csv"
        f.write_text("a,b\n1,2\n")
        mock_client = type("Mock", (), {
            "create_lookup_file": lambda self, **kw: {
                "status_code": 409,
                "body": {"errors": [{"message": "exists"}]},
            }
        })()
        monkeypatch.setattr(create_lookup, "get_ngsiem_client", lambda: mock_client)
        monkeypatch.setattr(sys, "argv", ["create_lookup.py", "--file", str(f), "--json"])
        with pytest.raises(SystemExit) as exc:
            create_lookup.main()
        assert exc.value.code == 1
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is False

    @pytest.mark.parametrize("name", ["notes.txt", "cs_feed.csv"])
    def test_main_rejects_bad_remote_name_before_upload(self, tmp_path, monkeypatch, capsys, name):
        f = tmp_path / "data.csv"
        f.write_text("a,b\n1,2\n")
        monkeypatch.setattr(create_lookup, "get_ngsiem_client",
                            lambda: pytest.fail("must not call the API"))
        monkeypatch.setattr(sys, "argv",
                            ["create_lookup.py", "--file", str(f), "--name", name, "--json"])
        with pytest.raises(SystemExit) as exc:
            create_lookup.main()
        assert exc.value.code == 1
        assert json.loads(capsys.readouterr().out)["success"] is False
