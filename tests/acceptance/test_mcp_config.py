"""三端用户级 Brain MCP 配置管理工具（brainkit mcp-config）端到端 CLI 验收测试。"""

from __future__ import annotations

import json
import tomllib

from tests.acceptance._util import run_cli, write


def test_mcp_config_cli_roundtrip_preserves_existing_configs_and_backs_up(tmp_path):
    brain_root = tmp_path / "brain"
    write(brain_root, "brain.toml", "")
    fake_py = write(brain_root, ".venv/Scripts/python.exe", b"stub")
    home = tmp_path / "home"

    # 预置三端已有配置（含其他 MCP 服务、顶层设置与 TOML 注释）
    write(
        home,
        ".claude.json",
        json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "node", "args": ["a.js"]}}}) + "\n",
    )
    write(
        home,
        ".codex/config.toml",
        '# 个人 Codex 配置\nmodel = "gpt-6.1-sol"\n\n[mcp_servers.other]\ncommand = "uvx"\nargs = ["x"]\n',
    )
    write(
        home,
        ".gemini/config/mcp_config.json",
        json.dumps({"mcpServers": {"kh": {"command": "python", "args": ["kh.py"]}}}) + "\n",
    )

    # 1. 只读 --check 发现 3 项 missing
    r_before = run_cli(
        "mcp-config",
        "--check",
        "--root",
        str(brain_root),
        "--target-root",
        str(home),
        "--format",
        "json",
    )
    assert r_before.returncode == 1, r_before.stderr
    before_payload = json.loads(r_before.stdout)
    assert {i["target"]: i["status"] for i in before_payload["items"]} == {
        "antigravity": "missing",
        "claude": "missing",
        "codex": "missing",
    }

    # 2. --write 备份原文件并安全合并写入三端
    r_write = run_cli(
        "mcp-config",
        "--write",
        "--root",
        str(brain_root),
        "--target-root",
        str(home),
        "--format",
        "json",
    )
    assert r_write.returncode == 0, r_write.stdout + r_write.stderr
    write_payload = json.loads(r_write.stdout)
    assert {i["target"]: i["status"] for i in write_payload["items"]} == {
        "antigravity": "ok",
        "claude": "ok",
        "codex": "ok",
    }

    # 3. 核验其他配置、注释完整保留且备份存在
    claude_data = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert claude_data["theme"] == "dark"
    assert claude_data["mcpServers"]["other"] == {"command": "node", "args": ["a.js"]}
    assert claude_data["mcpServers"]["brain"]["command"] == fake_py.resolve().as_posix()

    codex_raw = (home / ".codex/config.toml").read_text(encoding="utf-8")
    assert "# 个人 Codex 配置" in codex_raw
    codex_data = tomllib.loads(codex_raw)
    assert codex_data["model"] == "gpt-6.1-sol"
    assert codex_data["mcp_servers"]["other"] == {"command": "uvx", "args": ["x"]}
    assert codex_data["mcp_servers"]["brain"]["args"] == [
        "-m",
        "brainkit",
        "mcp",
        "--root",
        brain_root.resolve().as_posix(),
    ]

    agy_data = json.loads((home / ".gemini/config/mcp_config.json").read_text(encoding="utf-8"))
    assert agy_data["mcpServers"]["kh"] == {"command": "python", "args": ["kh.py"]}
    assert agy_data["mcpServers"]["brain"]["command"] == fake_py.resolve().as_posix()

    backups = list((brain_root / ".brain/backups").glob("*/mcp-config/*/*"))
    assert len(backups) == 3

    # 4. 二次只读 --check 全部 ok
    r_after = run_cli(
        "mcp-config",
        "--check",
        "--root",
        str(brain_root),
        "--target-root",
        str(home),
        "--format",
        "json",
    )
    assert r_after.returncode == 0, r_after.stdout + r_after.stderr


def test_mcp_config_cli_requires_force_on_different_entry(tmp_path):
    brain_root = tmp_path / "brain"
    write(brain_root, "brain.toml", "")
    other_py = write(tmp_path, "other-python.exe", b"stub")
    home = tmp_path / "home"
    write(
        home,
        ".claude.json",
        json.dumps({"mcpServers": {"brain": {"command": "/old/python", "args": ["-m", "old"]}}}) + "\n",
    )

    r_refused = run_cli(
        "mcp-config",
        "--write",
        "--targets",
        "claude",
        "--root",
        str(brain_root),
        "--target-root",
        str(home),
        "--python",
        str(other_py),
        "--format",
        "json",
    )
    assert r_refused.returncode == 1
    assert json.loads(r_refused.stdout)["items"][0]["status"] == "refused"

    r_forced = run_cli(
        "mcp-config",
        "--write",
        "--force",
        "--targets",
        "claude",
        "--root",
        str(brain_root),
        "--target-root",
        str(home),
        "--python",
        str(other_py),
        "--format",
        "json",
    )
    assert r_forced.returncode == 0
    assert json.loads(r_forced.stdout)["items"][0]["status"] == "ok"
