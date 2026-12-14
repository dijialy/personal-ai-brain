"""brainkit.setup_cli 一站式环境准备与检查单元测试。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from brainkit.setup_cli import ensure_mcp_venv, main
from tests.acceptance._util import run_cli

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_isolated_brain(tmp_path: Path) -> tuple[Path, Path, Path]:
    brain_root = tmp_path / "brain_repo"
    brain_root.mkdir(parents=True)

    (brain_root / "brain.toml").write_bytes((REPO_ROOT / "brain.toml").read_bytes())
    (brain_root / "registry").mkdir()
    (brain_root / "registry" / "rules.yaml").write_bytes(
        (REPO_ROOT / "registry" / "rules.yaml").read_bytes()
    )
    shutil.copytree(
        REPO_ROOT / "brainkit",
        brain_root / "brainkit",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    rules_dir = brain_root / "brain" / "rules" / "global"
    rules_dir.mkdir(parents=True)
    (rules_dir / "10-demo.md").write_bytes(
        "---\ntitle: 测试规则\n---\n\n- 仅用于隔离测试的全局规则。\n".encode()
    )

    skill_dir = brain_root / "brain" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_bytes(
        "---\nname: demo-skill\ndescription: 隔离测试技能\n---\n\n测试技能正文。\n".encode()
    )

    for folder in ("projects", "memory", "knowledge", "experience"):
        (brain_root / "brain" / folder).mkdir(parents=True, exist_ok=True)

    home = tmp_path / "home"
    sample_proj = tmp_path / "sample_proj"
    sample_proj.mkdir()
    (sample_proj / "AGENTS.md").write_bytes(b"# Sample Project\n")
    (sample_proj / "README.md").write_bytes(b"# Sample App\n")
    proj_skill = sample_proj / ".agents" / "skills" / "proj-skill"
    proj_skill.mkdir(parents=True)
    (proj_skill / "SKILL.md").write_bytes(
        "---\nname: proj-skill\ndescription: 示例项目技能\n---\n\n项目技能正文。\n".encode()
    )
    return brain_root, home, sample_proj


def _run_cli(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_help_shows_readonly_starting_points() -> None:
    help_result = run_cli("--help")
    assert help_result.returncode == 0
    assert "setup --check" in help_result.stdout
    assert "project context . --compact" in help_result.stdout
    assert "setup --apply" not in help_result.stdout


def test_text_check_identifies_drift_without_recommending_overwrite(tmp_path: Path) -> None:
    brain_root, home, _ = _make_isolated_brain(tmp_path)
    args = ["--root", brain_root, "--target-root", home, "--skip-handshake"]
    assert run_cli("setup", "--apply", *args).returncode == 0
    rules = home / ".codex/AGENTS.md"
    changed = rules.read_bytes() + b"local changes\n"
    rules.write_bytes(changed)
    check = run_cli("setup", "--check", *args)
    assert check.returncode == 1 and "overall fail" in check.stdout
    assert "本地改动" in check.stdout and str(rules) in check.stdout
    assert "5/6" in check.stdout and "3/3" in check.stdout
    assert "--force" not in check.stdout
    assert rules.read_bytes() == changed


def test_readonly_check_reports_missing_and_creates_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    brain_root, home, sample_proj = _make_isolated_brain(tmp_path)

    code, out, err = _run_cli(
        capsys,
        [
            "--check",
            "--root",
            str(brain_root),
            "--target-root",
            str(home),
            "--projects",
            str(sample_proj),
            "--format",
            "json",
        ],
    )
    assert code == 1
    assert err == ""
    data = json.loads(out)
    assert data["version"] == 1
    assert data["mode"] == "check"
    assert data["ok"] is False
    assert data["venv"]["status"] == "missing"
    assert all(item["status"] == "missing" for item in data["gen"])
    assert all(item["status"] == "missing" for item in data["mcp_config"])
    assert data["handshake"]["ok"] is False
    assert len(data["projects"]) == 1
    assert data["projects"][0]["registered"] is False
    assert not home.exists()
    assert not (brain_root / ".venv-mcp").exists()
    assert not (sample_proj / "CLAUDE.md").exists()
    assert list((brain_root / "brain" / "projects").glob("*.md")) == []


def test_apply_check_and_idempotency_with_real_mcp_handshake(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    brain_root, home, sample_proj = _make_isolated_brain(tmp_path)

    # 预先写入三端已有同级 MCP 条目与 TOML 注释，验证合并不会破坏已有配置
    home.mkdir(parents=True)
    (home / ".claude.json").write_bytes(
        json.dumps(
            {"theme": "dark", "mcpServers": {"other": {"command": "node", "args": ["x.js"]}}},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        + b"\n"
    )
    agy_cfg = home / ".gemini" / "config" / "mcp_config.json"
    agy_cfg.parent.mkdir(parents=True)
    agy_cfg.write_bytes(
        json.dumps(
            {"mcpServers": {"keep": {"command": "uv", "args": ["run"]}}},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        + b"\n"
    )
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_bytes(
        (
            "# 保留已有注释\n"
            'model = "gpt-5"\n\n'
            "[mcp_servers.other]\n"
            'command = "npx"\n'
            'args = ["-y", "foo"]\n'
        ).encode()
    )

    code, out, err = _run_cli(
        capsys,
        [
            "--apply",
            "--root",
            str(brain_root),
            "--target-root",
            str(home),
            "--projects",
            str(sample_proj),
            "--format",
            "json",
        ],
    )
    assert code == 0, out + err
    applied = json.loads(out)
    assert applied["mode"] == "apply"
    assert applied["ok"] is True
    assert applied["venv"]["status"] == "ok"

    pth_path = Path(applied["venv"]["pth"])
    assert pth_path.is_file()
    pth_raw = pth_path.read_bytes()
    assert b"\r" not in pth_raw
    assert str(brain_root.resolve()) in pth_raw.decode("utf-8").splitlines()

    # 校验三端全局规则与技能均已同步到 tmp_path/home
    assert (home / ".claude" / "CLAUDE.md").is_file()
    assert (home / ".claude" / "skills" / "demo-skill" / "SKILL.md").is_file()
    assert (home / ".codex" / "AGENTS.md").is_file()
    assert (home / ".agents" / "skills" / "demo-skill" / "SKILL.md").is_file()
    assert (home / ".gemini" / "GEMINI.md").is_file()
    assert (home / ".gemini" / "config" / "skills" / "demo-skill" / "SKILL.md").is_file()

    # 校验三端 MCP 配置保留已有同级条目与 TOML 注释
    claude_data = json.loads((home / ".claude.json").read_bytes().decode("utf-8"))
    assert claude_data["theme"] == "dark"
    assert "other" in claude_data["mcpServers"]
    assert claude_data["mcpServers"]["brain"]["command"] == applied["venv"]["python"]

    agy_data = json.loads(agy_cfg.read_bytes().decode("utf-8"))
    assert "keep" in agy_data["mcpServers"]
    assert agy_data["mcpServers"]["brain"]["command"] == applied["venv"]["python"]

    codex_text = codex_cfg.read_bytes().decode("utf-8")
    assert "# 保留已有注释" in codex_text
    codex_data = tomllib.loads(codex_text)
    assert codex_data["model"] == "gpt-5"
    assert "other" in codex_data["mcp_servers"]
    assert codex_data["mcp_servers"]["brain"]["command"] == applied["venv"]["python"]

    # 校验项目已注册为 draft 并完成桥接同步
    assert len(applied["projects"]) == 1
    assert applied["projects"][0]["registered"] is True
    assert all(s["status"] == "ok" for s in applied["projects"][0]["sync_items"])
    assert (sample_proj / "CLAUDE.md").read_bytes() == b"@AGENTS.md\n"
    assert (sample_proj / ".claude" / "skills" / "proj-skill" / "SKILL.md").is_file()
    prj_record = brain_root / "brain" / "projects" / "sample-proj.md"
    assert prj_record.is_file()
    assert "status: draft" in prj_record.read_bytes().decode("utf-8")

    # 校验跨目录无 PYTHONPATH 真实 stdio MCP 握手
    assert applied["handshake"]["ok"] is True
    assert applied["handshake"]["projects_count"] == 1

    # 第二次 --check 必须直接返回 0 且 ok=True
    code2, out2, _ = _run_cli(
        capsys,
        [
            "--check",
            "--root",
            str(brain_root),
            "--target-root",
            str(home),
            "--projects",
            str(sample_proj),
            "--format",
            "json",
        ],
    )
    assert code2 == 0
    checked = json.loads(out2)
    assert checked["mode"] == "check"
    assert checked["ok"] is True
    assert checked["handshake"]["ok"] is True
    assert checked["handshake"]["projects_count"] == 1

    # 幂等性：再次执行 --apply 仍返回 0 且不破坏已有记录
    code3, out3, _ = _run_cli(
        capsys,
        [
            "--apply",
            "--root",
            str(brain_root),
            "--target-root",
            str(home),
            "--projects",
            str(sample_proj),
            "--format",
            "json",
        ],
    )
    assert code3 == 0
    reapplied = json.loads(out3)
    assert reapplied["ok"] is True
    assert reapplied["handshake"]["ok"] is True


def test_mcp_config_recognizes_setup_interpreter(tmp_path: Path) -> None:
    brain_root, home, _ = _make_isolated_brain(tmp_path)
    args = ["--root", brain_root, "--target-root", home, "--format", "json"]
    installed = run_cli("setup", "--apply", "--skip-handshake", *args)
    assert installed.returncode == 0, installed.stderr
    checked = run_cli("mcp-config", "--check", "--verify-runtime", *args)
    result = json.loads(checked.stdout)
    assert [i["status"] for i in result["items"]] == ["ok", "ok", "ok"]
    assert result["command"] == json.loads(installed.stdout)["venv"]["python"]
    assert result["runtime"]["matches_root"] and checked.returncode == 0


def test_check_detects_server_startup_failure_even_when_package_is_visible(tmp_path: Path) -> None:
    brain_root, home, _ = _make_isolated_brain(tmp_path)
    args = ["--root", brain_root, "--target-root", home, "--format", "json"]
    installed = run_cli("setup", "--apply", "--skip-handshake", *args)
    assert installed.returncode == 0, installed.stderr
    (brain_root / "brainkit/mcp/server.py").write_bytes(
        b'import sys\nsys.stderr.write("!" * 100000)\nraise ImportError("server unavailable")\n'
    )
    checked = run_cli("setup", "--check", *args)
    result = json.loads(checked.stdout)
    assert checked.returncode == 1
    assert not result["ok"] and not result["handshake"]["ok"]
    assert "server unavailable" in result["handshake"]["detail"]
    assert len(result["handshake"]["detail"]) < 8192
    skipped = run_cli("setup", "--check", "--skip-handshake", *args)
    assert skipped.returncode == 0 and json.loads(skipped.stdout)["handshake"]["skipped"]


def test_handshake_surfaces_partial_scan(tmp_path: Path) -> None:
    brain_root, home, _ = _make_isolated_brain(tmp_path)
    (brain_root / "brain/projects/broken.md").write_bytes(b"\xff")
    installed = run_cli("setup", "--apply", "--root", brain_root, "--target-root", home, "--format", "json")
    result = json.loads(installed.stdout)
    assert installed.returncode == 0 and result["handshake"]["ok"]
    assert result["handshake"]["partial"] is True
    assert result["handshake"]["diagnostics"] == {"invalid": 1}


def test_reject_adopt_or_force_with_check(tmp_path: Path) -> None:
    brain_root, home, _ = _make_isolated_brain(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        main(["--check", "--adopt", "--root", str(brain_root), "--target-root", str(home)])
    assert exc_info.value.code == 2


def test_ensure_mcp_venv_rejects_linked_dir(tmp_path: Path) -> None:
    brain_root, _, _ = _make_isolated_brain(tmp_path)
    real_dir = tmp_path / "real_venv"
    real_dir.mkdir()
    link_dir = tmp_path / "linked_venv"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
            check=True,
            capture_output=True,
        )
    else:
        link_dir.symlink_to(real_dir, target_is_directory=True)

    with pytest.raises(ValueError, match="链接"):
        ensure_mcp_venv(brain_root, link_dir, apply=False)


def test_skip_handshake_and_text_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    brain_root, home, _ = _make_isolated_brain(tmp_path)
    code, out, err = _run_cli(
        capsys,
        [
            "--apply",
            "--skip-handshake",
            "--root",
            str(brain_root),
            "--target-root",
            str(home),
            "--format",
            "text",
        ],
    )
    assert code == 0, out + err
    assert "handshake skipped" in out
    assert "overall ok" in out
