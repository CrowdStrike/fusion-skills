"""Tests for update_lookup.py."""

import json
import sys

import pytest

import update_lookup

OK = {"status_code": 200, "body": {"errors": []}}


def _capturing_client(monkeypatch, method, response=None):
    """Patch get_ngsiem_client with a client whose `method` records its kwargs."""
    captured = {}

    def _call(self, **kw):
        captured.update(kw)
        return response or OK

    client = type("Mock", (), {method: _call})()
    monkeypatch.setattr(update_lookup, "get_ngsiem_client", lambda: client)
    return captured


@pytest.fixture
def csv_file(tmp_path):
    f = tmp_path / "data.csv"
    f.write_text("ip,category\n10.0.0.1,c2\n")
    return f


class TestUpdateLookup:
    """Replace mode: the whole file is swapped in."""

    def test_successful_update(self, csv_file, monkeypatch, fake_credentials):
        _capturing_client(monkeypatch, "update_lookup_file")
        success, msg = update_lookup.update_lookup(str(csv_file), "test.csv")
        assert success
        assert "updated" in msg.lower()

    def test_failed_update(self, csv_file, monkeypatch, fake_credentials):
        _capturing_client(monkeypatch, "update_lookup_file", {
            "status_code": 404, "body": {"errors": [{"message": "lookup file not found"}]},
        })
        success, msg = update_lookup.update_lookup(str(csv_file), "missing.csv")
        assert not success
        assert "not found" in msg.lower()

    def test_bad_status_without_errors(self, csv_file, monkeypatch, fake_credentials):
        """A non-success status with no errors array still reports failure."""
        _capturing_client(monkeypatch, "update_lookup_file", {"status_code": 500, "body": {"errors": []}})
        success, msg = update_lookup.update_lookup(str(csv_file), "test.csv")
        assert not success
        assert "500" in msg

    @pytest.mark.parametrize("kwargs, expected", [({}, "all"), ({"search_domain": "falcon"}, "falcon")])
    def test_sends_filename_and_search_domain(self, csv_file, monkeypatch, fake_credentials,
                                              kwargs, expected):
        captured = _capturing_client(monkeypatch, "update_lookup_file")
        update_lookup.update_lookup(str(csv_file), "remote.csv", **kwargs)
        assert captured["filename"] == "remote.csv"
        assert captured["search_domain"] == expected


class TestUpdateEntries:
    """Append and update modes go to the entries endpoint."""

    def test_append_sends_mode_without_keys(self, csv_file, monkeypatch, fake_credentials):
        captured = _capturing_client(monkeypatch, "update_lookup_file_entries")
        success, msg = update_lookup.update_entries(str(csv_file), "remote.csv", "append")
        assert success
        assert "appended" in msg
        assert captured["update_mode"] == "append"
        assert captured["filename"] == "remote.csv"
        assert captured["search_domain"] == "all"
        assert "key_columns" not in captured and "ignore_case" not in captured

    @pytest.mark.parametrize("ignore_case, expected", [(False, "false"), (True, "true")])
    def test_update_sends_keys_and_case(self, csv_file, monkeypatch, fake_credentials,
                                        ignore_case, expected):
        captured = _capturing_client(monkeypatch, "update_lookup_file_entries")
        success, _msg = update_lookup.update_entries(
            str(csv_file), "remote.csv", "update", key_columns=["user", "domain"],
            ignore_case=ignore_case,
        )
        assert success
        assert captured["update_mode"] == "update"
        assert captured["key_columns"] == "user,domain"
        # The API requires ignore_case in update mode, so it's always sent.
        assert captured["ignore_case"] == expected

    def test_update_without_keys_fails_before_the_api(self, csv_file, monkeypatch, fake_credentials):
        monkeypatch.setattr(update_lookup, "get_ngsiem_client",
                            lambda: pytest.fail("must not call the API"))
        success, msg = update_lookup.update_entries(str(csv_file), "remote.csv", "update")
        assert not success
        assert "key-columns" in msg

    def test_api_error_is_reported(self, csv_file, monkeypatch, fake_credentials):
        _capturing_client(monkeypatch, "update_lookup_file_entries", {
            "status_code": 400,
            "body": {"errors": [{"message": "Inconsistent number of columns in CSV file"}]},
        })
        success, msg = update_lookup.update_entries(str(csv_file), "remote.csv", "append")
        assert not success
        assert "Inconsistent" in msg


    def test_unknown_mode_fails_before_the_api(self, csv_file, monkeypatch, fake_credentials):
        monkeypatch.setattr(update_lookup, "get_ngsiem_client",
                            lambda: pytest.fail("must not call the API"))
        success, msg = update_lookup.update_entries(str(csv_file), "remote.csv", "replace")
        assert not success
        assert msg == "Unknown entries mode 'replace' (expected append or update)"

    def test_missing_file_returns_the_api_message(self, csv_file, monkeypatch, fake_credentials):
        """Append doesn't create a file: live, a missing name gets 404 "lookup file not found"."""
        _capturing_client(monkeypatch, "update_lookup_file_entries", {
            "status_code": 404,
            "body": {"errors": [{"code": 404, "message": "lookup file not found"}], "resources": None},
        })
        success, msg = update_lookup.update_entries(str(csv_file), "missing.csv", "append")
        assert (success, msg) == (False, "lookup file not found")


class TestMain:
    """Test the CLI entry point."""

    @pytest.mark.parametrize("extra, mode", [
        ([], "replace"),
        (["--mode", "append"], "append"),
        (["--mode", "update", "--key-columns", "ip"], "update"),
    ], ids=["replace", "append", "update"])
    def test_main_text_success_names_the_file_and_mode(
        self, csv_file, monkeypatch, fake_credentials, capsys, extra, mode,
    ):
        method = "update_lookup_file" if mode == "replace" else "update_lookup_file_entries"
        _capturing_client(monkeypatch, method)
        monkeypatch.setattr(sys, "argv", [
            "update_lookup.py", "--name", "remote.csv", "--file", str(csv_file), *extra,
        ])
        update_lookup.main()
        out = capsys.readouterr().out
        assert "Filename : remote.csv" in out
        assert f"Mode     : {mode}" in out

    @pytest.mark.parametrize("extra", [
        ["--mode", "append"],
        ["--mode", "update", "--key-columns", "ip"],
    ], ids=["append", "update"])
    def test_main_text_failure_prints_the_api_error_and_exits_1(
        self, csv_file, monkeypatch, fake_credentials, capsys, extra,
    ):
        _capturing_client(monkeypatch, "update_lookup_file_entries", {
            "status_code": 404, "body": {"errors": [{"message": "lookup file not found"}]},
        })
        monkeypatch.setattr(sys, "argv", [
            "update_lookup.py", "--name", "remote.csv", "--file", str(csv_file), *extra,
        ])
        with pytest.raises(SystemExit) as exc:
            update_lookup.main()
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert "FAILED: lookup file not found" in captured.err
        assert "Mode     :" not in captured.out

    def test_main_missing_file_exits(self, monkeypatch, capsys):
        monkeypatch.setattr(
            sys, "argv",
            ["update_lookup.py", "--name", "x.csv", "--file", "/nope/x.csv", "--json"],
        )
        with pytest.raises(SystemExit) as exc:
            update_lookup.main()
        assert exc.value.code == 1
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is False

    def test_main_replace_json(self, csv_file, monkeypatch, fake_credentials, capsys):
        _capturing_client(monkeypatch, "update_lookup_file")
        monkeypatch.setattr(
            sys, "argv",
            ["update_lookup.py", "--name", "remote.csv", "--file", str(csv_file), "--json"],
        )
        update_lookup.main()
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is True
        assert out["filename"] == "remote.csv"
        assert out["mode"] == "replace"

    def test_main_update_mode_passes_keys(self, csv_file, monkeypatch, fake_credentials, capsys):
        captured = _capturing_client(monkeypatch, "update_lookup_file_entries")
        monkeypatch.setattr(sys, "argv", [
            "update_lookup.py", "--name", "remote.csv", "--file", str(csv_file),
            "--mode", "update", "--key-columns", "ip, host", "--ignore-case", "--json",
        ])
        update_lookup.main()
        assert json.loads(capsys.readouterr().out)["mode"] == "update"
        assert captured["key_columns"] == "ip,host"
        assert captured["ignore_case"] == "true"

    @pytest.mark.parametrize("name, extra, expected", [
        ("remote.csv", ["--mode", "update"], "needs --key-columns"),
        ("remote.csv", ["--mode", "append", "--key-columns", "ip"], "apply only to --mode update"),
        ("remote.csv", ["--ignore-case"], "apply only to --mode update"),
        ("remote.json", ["--mode", "append"], "CSV lookups only"),
        ("remote.json", ["--mode", "update", "--key-columns", "ip"], "CSV lookups only"),
    ])
    def test_main_rejects_options_that_dont_fit_the_mode(
        self, csv_file, monkeypatch, capsys, name, extra, expected,
    ):
        monkeypatch.setattr(update_lookup, "get_ngsiem_client",
                            lambda: pytest.fail("must not call the API"))
        monkeypatch.setattr(sys, "argv", [
            "update_lookup.py", "--name", name, "--file", str(csv_file), "--json", *extra,
        ])
        with pytest.raises(SystemExit) as exc:
            update_lookup.main()
        assert exc.value.code == 1
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is False
        assert expected in out["error"]

    @pytest.mark.parametrize("name, extra", [
        ("remote.txt", []),
        # An uppercase extension gets the name error, not the CSV-only mode error.
        ("blocklist.CSV", ["--mode", "append"]),
    ])
    def test_main_rejects_bad_remote_name_before_upload(
        self, csv_file, monkeypatch, capsys, name, extra,
    ):
        monkeypatch.setattr(update_lookup, "get_ngsiem_client",
                            lambda: pytest.fail("must not call the API"))
        monkeypatch.setattr(sys, "argv", [
            "update_lookup.py", "--name", name, "--file", str(csv_file), "--json", *extra,
        ])
        with pytest.raises(SystemExit) as exc:
            update_lookup.main()
        assert exc.value.code == 1
        assert ".csv or .json" in json.loads(capsys.readouterr().out)["error"]
