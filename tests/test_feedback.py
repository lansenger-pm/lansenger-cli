import json
import os

from typer.testing import CliRunner

from lansenger_cli.main import app
from lansenger_cli.utils import set_active_profile, set_json_output


def _reset_globals():
    set_json_output(False)
    set_active_profile("default")


def test_feedback_lifecycle(tmp_path, monkeypatch):
    _reset_globals()
    path = tmp_path / "feedback.jsonl"
    monkeypatch.setenv("LANSENGER_FEEDBACK_FILE", str(path))
    runner = CliRunner()

    added = runner.invoke(app, ["--json", "feedback", "add", "add a --json flag", "--by", "agent"])
    assert added.exit_code == 0, added.stdout
    feedback_id = json.loads(added.stdout)["id"]
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"

    listed = runner.invoke(app, ["--json", "feedback", "list", "--status", "pending"])
    payload = json.loads(listed.stdout)
    assert listed.exit_code == 0
    assert payload["count"] == 1

    resolved = runner.invoke(
        app,
        ["--json", "feedback", "resolve", feedback_id, "--status", "done", "--note", "shipped"],
    )
    assert resolved.exit_code == 0, resolved.stdout

    after = json.loads(runner.invoke(app, ["--json", "feedback", "list"]).stdout)
    assert after["counts"]["done"] == 1
    assert after["counts"]["pending"] == 0
    assert after["items"][0]["note"] == "shipped"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_feedback_default_path_permissions(tmp_path, monkeypatch):
    _reset_globals()
    monkeypatch.delenv("LANSENGER_FEEDBACK_FILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    result = CliRunner().invoke(app, ["feedback", "add", "secure default path"])
    assert result.exit_code == 0, result.stdout
    directory = tmp_path / "home" / ".config" / "lansenger"
    path = directory / "feedback.jsonl"
    assert oct(os.stat(directory).st_mode & 0o777) == "0o700"
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


def test_feedback_duplicate_and_invalid_status(tmp_path, monkeypatch):
    _reset_globals()
    monkeypatch.setenv("LANSENGER_FEEDBACK_FILE", str(tmp_path / "feedback.jsonl"))
    runner = CliRunner()
    assert runner.invoke(app, ["feedback", "add", "same text"]).exit_code == 0
    duplicate = runner.invoke(app, ["--json", "feedback", "add", "same text"])
    assert duplicate.exit_code == 1
    assert json.loads(duplicate.stdout)["reason"] == "duplicate"
    assert runner.invoke(app, ["feedback", "list", "--status", "bogus"]).exit_code == 1


def test_feedback_rejects_credentials_without_writing(tmp_path, monkeypatch):
    _reset_globals()
    path = tmp_path / "feedback.jsonl"
    monkeypatch.setenv("LANSENGER_FEEDBACK_FILE", str(path))
    result = CliRunner().invoke(app, ["--json", "feedback", "add", "access_token=abcd1234"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "FEEDBACK_CREDENTIAL_REJECTED"
    assert not path.exists()


def test_feedback_unknown_id_and_existing_mode_repair(tmp_path, monkeypatch):
    _reset_globals()
    path = tmp_path / "feedback.jsonl"
    path.write_text(json.dumps({"id": "fb-old", "status": "done", "suggestion": "old"}) + "\n", encoding="utf-8")
    os.chmod(path, 0o644)
    monkeypatch.setenv("LANSENGER_FEEDBACK_FILE", str(path))
    runner = CliRunner()
    assert runner.invoke(app, ["feedback", "add", "new"]).exit_code == 0
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    missing = runner.invoke(app, ["--json", "feedback", "resolve", "fb-missing", "--status", "done"])
    assert missing.exit_code == 1
    assert json.loads(missing.stdout)["error"]["code"] == "FEEDBACK_NOT_FOUND"
