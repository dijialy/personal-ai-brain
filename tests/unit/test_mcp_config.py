"""客户端用户级 Brain MCP 配置检查与安全合并单元测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from brainkit.mcp_config import (
    ConfigBackups,
    editable_install_status,
    main,
    manage_mcp_configs,
    resolve_python_cmd,
)


def _setup_repo(tmp_path: Path, *, with_venv: str | None = "win") -> tuple[Path, Path, str]:
    root = tmp_path / "brain_repo"
    root.mkdir(parents=True)
    (root / "brain.toml").write_bytes(b"[brain]\nversion = 1\n")
    home = tmp_path / "home"
    if with_venv == "win":
        py = root / ".venv/Scripts/python.exe"
        py.parent.mkdir(parents=True)
        py.write_bytes(b"")
        expected_py = py.resolve().as_posix()
    elif with_venv == "posix":
        py = root / ".venv/bin/python"
        py.parent.mkdir(parents=True)
        py.write_bytes(b"")
        expected_py = py.resolve().as_posix()
    else:
        expected_py = Path(sys.executable).resolve().as_posix()
    return root, home, expected_py


def _junction(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def _run_cli(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_fresh_check_write_and_idempotency(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, home, expected_py = _setup_repo(tmp_path)

    code, out, err = _run_cli(
        capsys,
        ["--check", "--root", str(root), "--target-root", str(home), "--format", "json"],
    )
    assert code == 1
    assert err == ""
    data = json.loads(out)
    assert data["version"] == 1
    assert data["server"] == "brain"
    assert data["command"] == expected_py
    assert data["args"] == ["-m", "brainkit", "mcp", "--root", root.resolve().as_posix()]
    assert "runtime" not in data
    assert [item["target"] for item in data["items"]] == ["antigravity", "claude", "codex"]
    assert [item["format"] for item in data["items"]] == ["json", "json", "toml"]
    assert all(item["status"] == "missing" for item in data["items"])
    assert all(set(item.keys()) == {"target", "format", "path", "status", "detail"} for item in data["items"])
    assert not home.exists()

    code, out, _ = _run_cli(
        capsys,
        ["--write", "--root", str(root), "--target-root", str(home), "--format", "json"],
    )
    assert code == 0
    written = json.loads(out)
    assert all(item["status"] == "ok" for item in written["items"])
    assert not (root / ".brain/backups").exists()

    claude_raw = (home / ".claude.json").read_bytes()
    codex_raw = (home / ".codex/config.toml").read_bytes()
    agy_raw = (home / ".gemini/config/mcp_config.json").read_bytes()
    for raw in (claude_raw, codex_raw, agy_raw):
        assert b"\r" not in raw
        assert raw.endswith(b"\n")

    expected_entry = {"command": expected_py, "args": ["-m", "brainkit", "mcp", "--root", root.resolve().as_posix()]}
    assert json.loads(claude_raw)["mcpServers"]["brain"] == expected_entry
    assert json.loads(agy_raw)["mcpServers"]["brain"] == expected_entry
    assert tomllib.loads(codex_raw.decode("utf-8"))["mcp_servers"]["brain"] == expected_entry

    code, out, _ = _run_cli(
        capsys,
        ["--check", "--root", str(root), "--target-root", str(home), "--format", "json"],
    )
    assert code == 0
    assert all(item["status"] == "ok" for item in json.loads(out)["items"])

    code, _, _ = _run_cli(
        capsys,
        ["--write", "--root", str(root), "--target-root", str(home), "--format", "json"],
    )
    assert code == 0
    assert not (root / ".brain/backups").exists()


def test_json_merge_preserves_other_keys_and_backs_up(tmp_path: Path) -> None:
    root, home, expected_py = _setup_repo(tmp_path)
    claude_path = home / ".claude.json"
    agy_path = home / ".gemini/config/mcp_config.json"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    agy_path.parent.mkdir(parents=True, exist_ok=True)

    orig_claude = json.dumps(
        {
            "numStartups": 42,
            "projects": {"E:/Brain": {"hasTrustDialogAccepted": True}},
            "note": "中文配置",
            "mcpServers": {
                "existing": {"command": "node", "args": ["srv.js"], "env": {"TOKEN": "keep"}},
            },
        },
        indent=2,
        ensure_ascii=False,
    ).encode("utf-8")
    orig_agy = json.dumps(
        {
            "theme": "dark",
            "mcpServers": {
                "dsh-cluster": {"command": "python", "args": ["-m", "dsh"]},
            },
        },
        indent=2,
    ).encode("utf-8")
    claude_path.write_bytes(orig_claude)
    agy_path.write_bytes(orig_agy)

    check = manage_mcp_configs(root=root, target_root=home, targets=["claude", "antigravity"], write=False)
    assert [i["status"] for i in check["items"]] == ["missing", "missing"]

    res = manage_mcp_configs(root=root, target_root=home, targets=["claude", "antigravity"], write=True)
    assert [i["status"] for i in res["items"]] == ["ok", "ok"]

    merged_claude = json.loads(claude_path.read_bytes())
    assert merged_claude["numStartups"] == 42
    assert merged_claude["projects"] == {"E:/Brain": {"hasTrustDialogAccepted": True}}
    assert merged_claude["note"] == "中文配置"
    assert merged_claude["mcpServers"]["existing"] == {
        "command": "node",
        "args": ["srv.js"],
        "env": {"TOKEN": "keep"},
    }
    assert merged_claude["mcpServers"]["brain"]["command"] == expected_py

    merged_agy = json.loads(agy_path.read_bytes())
    assert merged_agy["theme"] == "dark"
    assert merged_agy["mcpServers"]["dsh-cluster"] == {"command": "python", "args": ["-m", "dsh"]}
    assert merged_agy["mcpServers"]["brain"]["command"] == expected_py

    claude_backups = list((root / ".brain/backups").rglob("mcp-config/claude/.claude.json"))
    agy_backups = list((root / ".brain/backups").rglob("mcp-config/antigravity/mcp_config.json"))
    assert len(claude_backups) == 1 and claude_backups[0].read_bytes() == orig_claude
    assert len(agy_backups) == 1 and agy_backups[0].read_bytes() == orig_agy


def test_toml_merge_preserves_comments_multiline_and_similar_names(tmp_path: Path) -> None:
    root, home, expected_py = _setup_repo(tmp_path)
    codex_path = home / ".codex/config.toml"
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    orig_toml = (
        "# 顶部注释保留\n"
        'model = "gpt-5"\n'
        'instructions = """\n'
        "[mcp_servers.brain]\n"
        'command = "fake-inside-multiline-string"\n'
        '"""\n'
        "matrix = [\n"
        '  ["[mcp_servers.brain]"],\n'
        "]\n\n"
        '[projects."E:\\\\Brain"]\n'
        'trust_level = "trusted"\n\n'
        "# 相似名称服务\n"
        "[mcp_servers.brain_dev]\n"
        'command = "node"\n'
        'args = ["dev.js"]\n\n'
        "[mcp_servers.brain-backup.env]\n"
        'MODE = "readonly"\n'
    )
    codex_path.write_bytes(orig_toml.encode("utf-8"))

    check = manage_mcp_configs(root=root, target_root=home, targets=["codex"], write=False)
    assert check["items"][0]["status"] == "missing"

    res = manage_mcp_configs(root=root, target_root=home, targets=["codex"], write=True)
    assert res["items"][0]["status"] == "ok"

    new_text = codex_path.read_bytes().decode("utf-8")
    assert "# 顶部注释保留" in new_text
    assert "# 相似名称服务" in new_text
    assert 'command = "fake-inside-multiline-string"' in new_text
    parsed = tomllib.loads(new_text)
    assert parsed["model"] == "gpt-5"
    assert parsed["projects"]["E:\\Brain"]["trust_level"] == "trusted"
    assert parsed["mcp_servers"]["brain_dev"] == {"command": "node", "args": ["dev.js"]}
    assert parsed["mcp_servers"]["brain-backup"] == {"env": {"MODE": "readonly"}}
    assert parsed["mcp_servers"]["brain"] == {
        "command": expected_py,
        "args": ["-m", "brainkit", "mcp", "--root", root.resolve().as_posix()],
    }

    backups = list((root / ".brain/backups").rglob("mcp-config/codex/config.toml"))
    assert len(backups) == 1 and backups[0].read_bytes() == orig_toml.encode("utf-8")


def test_different_entry_requires_force_and_cleans_toml_subsections(tmp_path: Path) -> None:
    root, home, expected_py = _setup_repo(tmp_path)
    claude_path = home / ".claude.json"
    codex_path = home / ".codex/config.toml"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.parent.mkdir(parents=True, exist_ok=True)

    # JSON 带 Windows 反斜杠和额外 env 字段 -> different
    orig_claude = json.dumps(
        {
            "mcpServers": {
                "brain": {
                    "command": expected_py.replace("/", "\\"),
                    "args": ["-m", "brainkit", "mcp", "--root", str(root.resolve())],
                    "env": {"PYTHONPATH": str(root.resolve())},
                },
                "keep": {"command": "uvx", "args": ["demo"]},
            }
        },
        indent=2,
    ).encode("utf-8")
    claude_path.write_bytes(orig_claude)

    # TOML 带引号表头、嵌套子表（含非连续子表）、相似名服务和下一段标题注释
    orig_codex = (
        'model = "gpt-5"\n\n'
        "[mcp_servers.brain.extra]\n"
        "timeout = 10\n\n"
        "# 中间其他服务\n"
        "[mcp_servers.brain_dev]\n"
        'command = "node"\n'
        'args = ["dev.js"]\n\n'
        '[mcp_servers."brain"] # 旧配置\n'
        'command = "python"\n'
        'args = ["-m", "brainkit", "mcp"]\n\n'
        "[mcp_servers.brain.env]\n"
        'PYTHONPATH = "E:/Brain"\n\n'
        "# 功能开关\n"
        "[features]\n"
        "shell_snapshot = true\n"
    ).encode()
    codex_path.write_bytes(orig_codex)

    check = manage_mcp_configs(root=root, target_root=home, targets=["claude", "codex"], write=False)
    assert [i["status"] for i in check["items"]] == ["different", "different"]

    # 未传 --force 时拒绝覆盖，原文件与备份目录不动
    refused = manage_mcp_configs(root=root, target_root=home, targets=["claude", "codex"], write=True, force=False)
    assert [i["status"] for i in refused["items"]] == ["refused", "refused"]
    assert claude_path.read_bytes() == orig_claude
    assert codex_path.read_bytes() == orig_codex
    assert not (root / ".brain/backups").exists()

    # 传 --force 后备份并规范化更新，保留注释与相邻表段
    forced = manage_mcp_configs(root=root, target_root=home, targets=["claude", "codex"], write=True, force=True)
    assert [i["status"] for i in forced["items"]] == ["ok", "ok"]

    new_claude = json.loads(claude_path.read_bytes())
    assert new_claude["mcpServers"]["keep"] == {"command": "uvx", "args": ["demo"]}
    assert new_claude["mcpServers"]["brain"] == {
        "command": expected_py,
        "args": ["-m", "brainkit", "mcp", "--root", root.resolve().as_posix()],
    }

    new_codex_text = codex_path.read_bytes().decode("utf-8")
    assert "# 中间其他服务" in new_codex_text
    assert "# 功能开关\n[features]\n" in new_codex_text
    assert "PYTHONPATH" not in new_codex_text
    assert "timeout = 10" not in new_codex_text
    parsed_codex = tomllib.loads(new_codex_text)
    assert parsed_codex["model"] == "gpt-5"
    assert parsed_codex["mcp_servers"]["brain_dev"] == {"command": "node", "args": ["dev.js"]}
    assert parsed_codex["features"] == {"shell_snapshot": True}
    assert parsed_codex["mcp_servers"]["brain"] == {
        "command": expected_py,
        "args": ["-m", "brainkit", "mcp", "--root", root.resolve().as_posix()],
    }


@pytest.mark.parametrize(
    ("toml_text", "expected_check_status"),
    [
        ('mcp_servers = { other = { command = "node", args = [] } }\n', "missing"),
        ('[mcp_servers]\nbrain = { command = "old", args = [] }\n', "different"),
        ('mcp_servers.brain.command = "old"\nmcp_servers.brain.args = []\n', "different"),
        ('mcp_servers = "not-a-table"\n', "unmanaged"),
        ("[[mcp_servers]]\nname = 'x'\n", "unmanaged"),
    ],
)
def test_toml_unsupported_or_non_table_layouts_are_refused(
    tmp_path: Path, toml_text: str, expected_check_status: str
) -> None:
    root, home, _ = _setup_repo(tmp_path)
    codex_path = home / ".codex/config.toml"
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    raw = toml_text.encode("utf-8")
    codex_path.write_bytes(raw)

    check = manage_mcp_configs(root=root, target_root=home, targets=["codex"], write=False)
    assert check["items"][0]["status"] == expected_check_status

    res = manage_mcp_configs(root=root, target_root=home, targets=["codex"], write=True, force=True)
    assert res["items"][0]["status"] == "refused"
    assert codex_path.read_bytes() == raw
    assert not (root / ".brain/backups").exists()


def test_corrupted_json_and_toml_are_unmanaged_and_refused(tmp_path: Path) -> None:
    root, home, _ = _setup_repo(tmp_path)
    claude_path = home / ".claude.json"
    codex_path = home / ".codex/config.toml"
    agy_path = home / ".gemini/config/mcp_config.json"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    agy_path.parent.mkdir(parents=True, exist_ok=True)

    bad_claude = b"{not valid json"
    bad_codex = b"[mcp_servers.brain\ncommand = 'x'\n"
    bad_agy = b'{"mcpServers": ["not", "object"]}'
    claude_path.write_bytes(bad_claude)
    codex_path.write_bytes(bad_codex)
    agy_path.write_bytes(bad_agy)

    check = manage_mcp_configs(root=root, target_root=home, write=False)
    assert [i["status"] for i in check["items"]] == ["unmanaged", "unmanaged", "unmanaged"]

    res = manage_mcp_configs(root=root, target_root=home, write=True, force=True)
    assert [i["status"] for i in res["items"]] == ["refused", "refused", "refused"]
    assert claude_path.read_bytes() == bad_claude
    assert codex_path.read_bytes() == bad_codex
    assert agy_path.read_bytes() == bad_agy
    assert not (root / ".brain/backups").exists()


def test_invalid_utf8_and_non_object_json_root_refused(tmp_path: Path) -> None:
    root, home, _ = _setup_repo(tmp_path)
    claude_path = home / ".claude.json"
    agy_path = home / ".gemini/config/mcp_config.json"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    agy_path.parent.mkdir(parents=True, exist_ok=True)

    claude_path.write_bytes(b"\xff\xfe\x00")
    agy_path.write_bytes(b'["list-root"]')

    check = manage_mcp_configs(root=root, target_root=home, targets=["claude", "antigravity"], write=False)
    assert [i["status"] for i in check["items"]] == ["unmanaged", "unmanaged"]

    res = manage_mcp_configs(root=root, target_root=home, targets=["claude", "antigravity"], write=True, force=True)
    assert [i["status"] for i in res["items"]] == ["refused", "refused"]
    assert claude_path.read_bytes() == b"\xff\xfe\x00"
    assert agy_path.read_bytes() == b'["list-root"]'


def test_symlink_junction_and_directory_targets_refused(tmp_path: Path) -> None:
    root, home, _ = _setup_repo(tmp_path)
    external_codex = tmp_path / "ext_codex"
    external_gemini = tmp_path / "ext_gemini"
    external_claude = tmp_path / "ext_claude"
    external_codex.mkdir()
    external_gemini.mkdir()
    external_claude.mkdir()

    # 父目录联接 & 目标本身是联接
    _junction(home / ".codex", external_codex)
    _junction(home / ".gemini", external_gemini)
    _junction(home / ".claude.json", external_claude)

    check = manage_mcp_configs(root=root, target_root=home, write=False)
    assert [i["status"] for i in check["items"]] == ["unmanaged", "unmanaged", "unmanaged"]

    res = manage_mcp_configs(root=root, target_root=home, write=True, force=True)
    assert [i["status"] for i in res["items"]] == ["refused", "refused", "refused"]
    assert list(external_codex.iterdir()) == []
    assert list(external_gemini.iterdir()) == []
    assert list(external_claude.iterdir()) == []

    # 普通目录占据配置文件路径同样拒绝
    home2 = tmp_path / "home2"
    (home2 / ".claude.json").mkdir(parents=True)
    res2 = manage_mcp_configs(root=root, target_root=home2, targets=["claude"], write=True, force=True)
    assert res2["items"][0]["status"] == "refused"


def test_python_resolution_precedence_and_unicode_spaces_root(tmp_path: Path) -> None:
    root_win, _, py_win = _setup_repo(tmp_path / "w", with_venv="win")
    assert resolve_python_cmd(root_win) == py_win

    root_posix, _, py_posix = _setup_repo(tmp_path / "p", with_venv="posix")
    assert resolve_python_cmd(root_posix) == py_posix

    root_none, _, py_sys = _setup_repo(tmp_path / "n", with_venv=None)
    assert resolve_python_cmd(root_none) == py_sys

    custom_py = tmp_path / "custom dir" / "python.exe"
    assert resolve_python_cmd(root_win, custom_py) == custom_py.resolve().as_posix()
    dedicated = root_win / ".venv-mcp" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    dedicated.parent.mkdir(parents=True)
    dedicated.touch()
    assert resolve_python_cmd(root_win) == dedicated.as_posix()
    assert resolve_python_cmd(root_win, custom_py) == custom_py.resolve().as_posix()

    # 含空格与中文的仓库根路径在 JSON 和 TOML 中均能往返校验
    unicode_root = tmp_path / "我的 Brain 目录"
    unicode_root.mkdir()
    home = tmp_path / "home_u"
    res = manage_mcp_configs(root=unicode_root, target_root=home, python=custom_py, write=True)
    assert [i["status"] for i in res["items"]] == ["ok", "ok", "ok"]
    assert res["args"][-1] == unicode_root.resolve().as_posix()


def test_cli_validation_target_subset_and_text_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, home, _ = _setup_repo(tmp_path)

    with pytest.raises(SystemExit) as exc:
        main(["--check", "--force", "--root", str(root), "--target-root", str(home)])
    assert exc.value.code == 2
    capsys.readouterr()

    code, _, err = _run_cli(
        capsys,
        ["--check", "--root", str(tmp_path / "missing_root"), "--target-root", str(home)],
    )
    assert code == 2
    assert "根目录不存在" in err

    code, _, err = _run_cli(
        capsys,
        ["--check", "--root", str(root), "--target-root", str(home), "--server-name", "bad.name"],
    )
    assert code == 2
    assert "无效的 MCP 服务名" in err

    code, out, _ = _run_cli(
        capsys,
        [
            "--write",
            "--root",
            str(root),
            "--target-root",
            str(home),
            "--targets",
            "codex",
            "claude",
            "--server-name",
            "brain_custom",
        ],
    )
    assert code == 0
    lines = [line for line in out.strip().splitlines() if line]
    assert len(lines) == 2
    assert lines[0].startswith("ok claude json ")
    assert lines[1].startswith("ok codex toml ")
    assert not (home / ".gemini/config/mcp_config.json").exists()
    assert "brain_custom" in json.loads((home / ".claude.json").read_bytes())["mcpServers"]
    assert "brain_custom" in tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"]


def test_backup_timestamp_collision_and_atomic_write_failure_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, home, _ = _setup_repo(tmp_path)

    class FixedTime:
        @staticmethod
        def now() -> datetime:
            return datetime(2026, 12, 4, 10, 0, 0)

    monkeypatch.setattr("brainkit.mcp_config.config.datetime", FixedTime)
    sample = tmp_path / "sample.json"
    b1 = ConfigBackups(root)
    dest1 = b1.copy_bytes(sample, "claude", b'{"v": 1}\n')
    b2 = ConfigBackups(root)
    dest2 = b2.copy_bytes(sample, "claude", b'{"v": 2}\n')
    assert b1.folder != b2.folder
    assert dest1.read_bytes() == b'{"v": 1}\n'
    assert dest2.read_bytes() == b'{"v": 2}\n'

    # 模拟 os.replace 失败：原文件完好、备份存在且不遗留临时文件
    claude_path = home / ".claude.json"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"keep": true}\n'
    claude_path.write_bytes(original)

    def _boom(_src: object, _dst: object) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr("brainkit.mcp_config.config.os.replace", _boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        manage_mcp_configs(root=root, target_root=home, targets=["claude"], write=True)

    assert claude_path.read_bytes() == original
    assert [p.name for p in claude_path.parent.iterdir()] == [".claude.json"]
    assert any(p.read_bytes() == original for p in (root / ".brain/backups").rglob(".claude.json"))


def test_editable_install_status_and_verify_runtime_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, home, _ = _setup_repo(tmp_path, with_venv=None)

    missing = editable_install_status(tmp_path / "nope/python.exe", root)
    assert missing["ok"] is False
    assert missing["python_exists"] is False

    fake_origin = (root / "brainkit/__init__.py").resolve().as_posix()
    other_origin = (tmp_path / "other_repo/brainkit/__init__.py").resolve().as_posix()

    with patch("brainkit.mcp_config.config.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"importable": True, "origin": fake_origin}),
            stderr="",
        )
        ok_status = editable_install_status(Path(sys.executable), root)
        assert ok_status["ok"] is True
        assert ok_status["importable"] is True
        assert ok_status["matches_root"] is True

        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"importable": True, "origin": other_origin}),
            stderr="",
        )
        mismatch = editable_install_status(Path(sys.executable), root)
        assert mismatch["ok"] is False
        assert mismatch["importable"] is True
        assert mismatch["matches_root"] is False

        nested = root / ".venv-mcp/Lib/site-packages/brainkit/__init__.py"
        mock_run.return_value.stdout = json.dumps({"importable": True, "origin": nested.as_posix()})
        assert not editable_install_status(Path(sys.executable), root)["matches_root"]

        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"importable": False, "origin": None}),
            stderr="",
        )
        not_installed = editable_install_status(Path(sys.executable), root)
        assert not_installed["ok"] is False
        assert not_installed["importable"] is False
        assert "pip install -e . --no-deps" in not_installed["detail"]

    # 真实子进程探测会剥离 PYTHONPATH，即使环境指向空临时仓库也不会误判
    fake_pkg = root / "brainkit"
    fake_pkg.mkdir()
    (fake_pkg / "__init__.py").write_bytes(b"")
    monkeypatch.setenv("PYTHONPATH", str(root))
    real_probe = editable_install_status(Path(sys.executable), root)
    assert real_probe["matches_root"] is False
    assert real_probe["ok"] is False

    # --verify-runtime 在 CLI 输出中带 runtime 字段并影响退出码
    manage_mcp_configs(root=root, target_root=home, write=True)
    with patch(
        "brainkit.mcp_config.config.editable_install_status",
        return_value={
            "python": Path(sys.executable).resolve().as_posix(),
            "python_exists": True,
            "importable": False,
            "matches_root": False,
            "origin": None,
            "ok": False,
            "detail": "未安装可编辑包",
        },
    ):
        code, out, _ = _run_cli(
            capsys,
            [
                "--check",
                "--root",
                str(root),
                "--target-root",
                str(home),
                "--verify-runtime",
                "--format",
                "json",
            ],
        )
    assert code == 1
    payload = json.loads(out)
    assert payload["runtime"]["ok"] is False
    assert all(item["status"] == "ok" for item in payload["items"])


def test_toml_crlf_comment_only_and_json_bom_and_default_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, home, expected_py = _setup_repo(tmp_path)
    claude_path = home / ".claude.json"
    codex_path = home / ".codex/config.toml"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.parent.mkdir(parents=True, exist_ok=True)

    # JSON 带 UTF-8 BOM；TOML 仅含注释且使用 CRLF
    orig_claude = b'\xef\xbb\xbf{"keep": 1}\r\n'
    orig_codex = b"# Codex comment only\r\n[mcp_servers]\r\nother = { command = \"node\", args = [] }\r\n"
    claude_path.write_bytes(orig_claude)
    codex_path.write_bytes(orig_codex)

    # 省略 --root 时自动向上定位 brain.toml
    subdir = root / "nested/dir"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    code, out, _ = _run_cli(
        capsys,
        ["--write", "--target-root", str(home), "--targets", "claude", "codex", "--format", "json"],
    )
    assert code == 0
    data = json.loads(out)
    assert [i["status"] for i in data["items"]] == ["ok", "ok"]
    assert data["args"] == ["-m", "brainkit", "mcp", "--root", root.resolve().as_posix()]

    # 写入后为干净 UTF-8 LF（无 BOM、无 CR），备份完整保留原始字节
    new_claude_raw = claude_path.read_bytes()
    new_codex_raw = codex_path.read_bytes()
    assert not new_claude_raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in new_claude_raw and b"\r" not in new_codex_raw
    assert json.loads(new_claude_raw)["keep"] == 1
    parsed_codex = tomllib.loads(new_codex_raw.decode("utf-8"))
    assert parsed_codex["mcp_servers"]["other"] == {"command": "node", "args": []}
    assert parsed_codex["mcp_servers"]["brain"]["command"] == expected_py

    claude_bk = list((root / ".brain/backups").rglob("mcp-config/claude/.claude.json"))
    codex_bk = list((root / ".brain/backups").rglob("mcp-config/codex/config.toml"))
    assert len(claude_bk) == 1 and claude_bk[0].read_bytes() == orig_claude
    assert len(codex_bk) == 1 and codex_bk[0].read_bytes() == orig_codex

