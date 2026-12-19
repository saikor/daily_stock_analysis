"""Platform transport and validation tests. Never contact an actual host."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ops


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "CONFIG", tmp_path / "settings.json")
    monkeypatch.setattr(ops.subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected command"))


def test_read_only_default(monkeypatch):
    ops.CONFIG.write_text(json.dumps(dict(host="review-test", port=12345)), encoding="utf-8-sig")
    sent = []

    def capture(cmd, **kw):
        sent.append(cmd)
        code = kw["input"].decode()
        compile(code, "remote", "exec")
        assert code.endswith("run_status(sys.modules['__main__'])\n")
        assert "PORT = 12345" in code
        return SimpleNamespace(returncode=0, stdout=None)

    monkeypatch.setattr(ops.subprocess, "run", capture)
    ops.main([])
    assert sent == [["ssh", *ops.SSH_OPTS, "review-test", "python3", "-"]]


def test_wsl_config_cannot_silently_use_native_host():
    ops.CONFIG.write_text(json.dumps(dict(host="review-test", port=12345, transport="wsl")))
    with pytest.raises(SystemExit):
        ops.main([])


@pytest.mark.parametrize("args", [[], ["status", "--host=-oProxyCommand=bad", "--port", "12345"],
                                  ["status", "--host", "abc", "--port", "65536"],
                                  ["apply", "--base", "abcdef0", "--host", "test"],
                                  ["day", "2024-02-31", "--host", "test"],
                                  ["preview", "--host", "abc", "--port", "12345", "--base", "abcdef0",
                                   "--build", "/srv/../daily_stock_analysis"]])
def test_reject_before_ssh(args):
    with pytest.raises(SystemExit) as exc:
        ops.main(args)
    assert exc.value.code == 2


def test_restore_wrong_digest(tmp_path):
    bundle = tmp_path / "fake"
    bundle.write_bytes(b"broken")
    with pytest.raises(ValueError, match="checksum"):
        ops.main(["restore", "--bundle", str(bundle), "--sha256", "0" * 64])


def test_release_plan_binds_destination(monkeypatch):
    args = ops.parse(["apply", "--host", "test", "--port", "12345", "--base", "abcdef0",
                      "--build", "/srv/daily_stock_analysis", "--plan-id", "1" * 64])
    monkeypatch.setattr(ops, "project", lambda _: Path.cwd())
    monkeypatch.setattr(ops.core, "local", lambda *_: {"changes": {"src/a.py": "secret"}})
    calls = []

    def capture(args, request):
        calls.append(request)
        return ""

    monkeypatch.setattr(ops, "program", capture)
    monkeypatch.setattr(ops, "ssh", lambda *a, **kw: '{"plan_id":"stale"}')
    with pytest.raises(ValueError, match="Stale"):
        ops.deploy(args)
    assert calls == [dict(mode="preview", destination=["test", sys.platform, "/srv/daily_stock_analysis", 12345])]


def test_day_rejects_unexpected_remote_path(tmp_path, monkeypatch):
    folder = tmp_path / "board-review-plan"
    folder.mkdir()
    for f in ["day_reader.py", "n9_verify.py", "n7_verify.py"]:
        (folder / f).touch()
    monkeypatch.setattr(ops, "project", lambda _: tmp_path / "repo")
    result = b'N9_JSON {"day":"2024-01-09","name":"../data.sqlite3"}'
    monkeypatch.setattr(ops, "ssh", lambda *a, **kw: result)
    with pytest.raises(ValueError, match="Invalid daily backup"):
        ops.main(["day", "2024-01-09", "--host", "test"])
    assert not (folder / "private-backups").exists()
