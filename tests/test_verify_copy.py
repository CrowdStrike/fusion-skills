"""Tests for verify_copy.py, which renames the copy verify-workflows.sh imports."""

import json
import subprocess
import sys

import pytest
import yaml

import verify_copy


def _rename(tmp_path, text, suffix=" [verify-ab12]"):
    src = tmp_path / "wf.yaml"
    src.write_text(text, encoding="utf-8")
    dest = tmp_path / "copy.yaml"
    name, new_name = verify_copy.write_copy(str(src), str(dest), suffix)
    return name, new_name, dest.read_text(encoding="utf-8")


@pytest.mark.parametrize("text, original", [
    ("name: Plain Name\ntrigger: {}\n", "Plain Name"),
    ("name: 'Bob''s Block'\ntrigger: {}\n", "Bob's Block"),
    ('name: "Q \\"x\\""\ntrigger: {}\n', 'Q "x"'),
    ("name: C:\\temp\\new\ntrigger: {}\n", "C:\\temp\\new"),
    ("name: \"X\"  # a note\ntrigger: {}\n", "X"),
    ("name: >-\n  Folded\n  Name\ntrigger: {}\n", "Folded Name"),
    ("name: |-\n  Two\n  Lines\ntrigger: {}\n", "Two\nLines"),
    ("# header\ntrigger: {}\nname: Last\n", "Last"),
    ("name: Café ✓\ntrigger: {}\n", "Café ✓"),
], ids=["plain", "single-quote", "escaped-double", "backslashes", "comment",
        "block-scalar", "literal-scalar", "name-not-first", "unicode"])
def test_copy_parses_to_original_name_plus_suffix(tmp_path, text, original):
    name, new_name, out = _rename(tmp_path, text)
    assert name == original
    assert new_name == original + " [verify-ab12]"
    assert yaml.safe_load(out)["name"] == new_name


def test_rest_of_file_is_unchanged(tmp_path):
    text = "# keep me\nname: 'A'  # note\ntrigger:\n  type: On demand\nactions:\n  x:\n    name: inner\n"
    _, _, out = _rename(tmp_path, text)
    before, after = text.splitlines(), out.splitlines()
    assert len(before) == len(after)
    assert [b for b, a in zip(before, after) if b != a] == ["name: 'A'  # note"]
    assert yaml.safe_load(out)["actions"]["x"]["name"] == "inner"


@pytest.mark.parametrize("text, error", [
    ("trigger: {}\n", "no top-level string 'name'"),
    ("name: [a, b]\n", "no top-level string 'name'"),
    ("name: 'unterminated\n", "not valid YAML"),
], ids=["missing", "not-a-string", "invalid"])
def test_refuses_files_it_cannot_rename(tmp_path, text, error):
    src = tmp_path / "wf.yaml"
    src.write_text(text, encoding="utf-8")
    dest = tmp_path / "copy.yaml"
    with pytest.raises(ValueError, match=error):
        verify_copy.write_copy(str(src), str(dest), " [verify-x]")
    assert not dest.exists()


def _main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["verify_copy.py", *argv])
    code = 0
    try:
        verify_copy.main()
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_prints_both_names_and_writes_copy(tmp_path, monkeypatch, capsys):
    src = tmp_path / "wf.yaml"
    src.write_text("name: 'Bob''s'\n", encoding="utf-8")
    dest = tmp_path / "copy.yaml"
    code, out, _ = _main(monkeypatch, capsys, str(src), str(dest), " [verify-1]")
    assert code == 0
    assert json.loads(out) == {"name": "Bob's", "deployed_name": "Bob's [verify-1]"}
    assert yaml.safe_load(dest.read_text(encoding="utf-8"))["name"] == "Bob's [verify-1]"


def test_name_mode_prints_parsed_name_without_writing(tmp_path, monkeypatch, capsys):
    src = tmp_path / "wf.yaml"
    src.write_text('name: "X"  # note\n', encoding="utf-8")
    code, out, _ = _main(monkeypatch, capsys, "--name", str(src))
    assert code == 0
    assert out == "X\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["wf.yaml"]


@pytest.mark.parametrize("argv", [["only-one.yaml"], ["a", "b"], ["a", "b", "c", "d"]],
                         ids=["one-arg", "two-args-no-flag", "four-args"])
def test_cli_rejects_wrong_arguments(monkeypatch, capsys, argv):
    code, out, err = _main(monkeypatch, capsys, *argv)
    assert code == 2
    assert "Usage:" in err and out == ""


def test_cli_fails_cleanly_without_a_name(tmp_path, monkeypatch, capsys):
    src = tmp_path / "wf.yaml"
    src.write_text("trigger: {}\n", encoding="utf-8")
    code, out, err = _main(monkeypatch, capsys, str(src), str(tmp_path / "c.yaml"), " [v]")
    assert code == 1
    assert "no top-level string 'name'" in err
    assert out == ""


def test_cli_reports_missing_file(tmp_path, monkeypatch, capsys):
    code, out, err = _main(monkeypatch, capsys, "--name", str(tmp_path / "nope.yaml"))
    assert code == 1
    assert err.startswith("ERROR:") and out == ""


def test_entry_point_runs_as_a_script(tmp_path):
    """The file runs directly, as verify-workflows.sh calls it."""
    src = tmp_path / "wf.yaml"
    src.write_text("name: Plain\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, verify_copy.__file__, "--name", str(src)],
        capture_output=True, text=True, check=False,
    )
    assert (result.returncode, result.stdout) == (0, "Plain\n")
