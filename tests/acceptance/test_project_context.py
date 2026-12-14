"""项目上下文中心与跨客户端桥接的端到端验收测试（真实 CLI + 真实 MCP stdio）。"""

import asyncio
import json
import subprocess
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.acceptance._util import cli_env, mini_registry, record, record_path, write


def run_cli(*args, cwd=None):
    return subprocess.run(
        [sys.executable, "-m", "brainkit", *args],
        cwd=str(cwd) if cwd else None,
        env=cli_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def call_mcp(root, tool_name, arguments):
    async def _run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "brainkit", "mcp", "--root", str(root)],
            env=cli_env(),
        )
        async with stdio_client(params) as (read, send), ClientSession(read, send) as session:
            await session.initialize()
            return await session.call_tool(tool_name, arguments)

    return asyncio.run(_run())


def test_project_init_sync_and_mcp_context_roundtrip(tmp_path):
    brain_root = tmp_path / "brain-repo"
    mini_registry(brain_root, "REC-", "FMT-")
    write(brain_root, "brain.toml", "")

    app_root = tmp_path / "demo-app"
    write(app_root, "README.md", "# Demo App\n\n演示应用。\n")
    write(app_root, "AGENTS.md", "# Demo App Rules\n\nFollow repo conventions.\n")
    write(
        app_root,
        ".agents/skills/demo-build/SKILL.md",
        "---\nname: demo-build\ndescription: How to build Demo App: run tests, check lint.\n---\n\n# Build\n",
    )
    nested_dir = app_root / "src" / "feature"
    nested_dir.mkdir(parents=True)

    # 1. CLI 注册项目并同步三端桥接
    init_res = run_cli(
        "project",
        "init",
        str(app_root),
        "--root",
        str(brain_root),
        "--status",
        "active",
        "--format",
        "json",
    )
    assert init_res.returncode == 0, init_res.stderr
    created = json.loads(init_res.stdout)
    assert created["id"] == "prj.demo-app"
    assert created["status"] == "active"

    check_before = run_cli("project", "sync", str(app_root), "--check", "--format", "json")
    assert check_before.returncode == 1
    before_items = {item["name"]: item["status"] for item in json.loads(check_before.stdout)["items"]}
    assert before_items == {"CLAUDE.md": "missing", "demo-build": "missing"}

    sync_write = run_cli("project", "sync", str(app_root), "--write", "--format", "json")
    assert sync_write.returncode == 0, sync_write.stderr
    assert (app_root / "CLAUDE.md").read_bytes() == b"@AGENTS.md\n"
    assert (app_root / ".claude" / "skills" / "demo-build" / "SKILL.md").is_file()

    check_after = run_cli("project", "sync", str(app_root), "--check", "--format", "json")
    assert check_after.returncode == 0

    # 2. 写入关联 active 与 draft 记录以及一条无关坏记录
    write(
        brain_root,
        record_path("demo-arch", "knowledge"),
        record(
            "demo-arch",
            "knowledge",
            title="核心架构说明",
            status="active",
            projects=["prj.demo-app"],
            body="分层清晰。",
        ),
    )
    write(
        brain_root,
        record_path("demo-pitfall", "experience"),
        record(
            "demo-pitfall",
            "experience",
            title="并发锁注意事项",
            status="draft",
            projects=["prj.demo-app"],
            applies_when="修改并发模块时",
            body="先拿锁再写盘。",
        ),
    )
    write(brain_root, record_path("broken"), b"---\nfield: !!bool typo\n---\n")

    # 3. 真实 MCP stdio 会话：列举项目 + 按子目录 cwd 一键拉齐项目上下文
    list_res = call_mcp(brain_root, "brain_list_projects", {})
    assert not list_res.is_error, list_res.content
    listed = json.loads(list_res.content[0].text)
    assert listed["partial"] is True and listed["diagnostics"] == {"invalid": 1}
    assert len(listed["projects"]) == 1
    assert listed["projects"][0]["id"] == "prj.demo-app"
    assert listed["projects"][0]["record_count"] == 2
    assert listed["projects"][0]["skill_count"] == 1

    ctx_res = call_mcp(brain_root, "brain_project_context", {"cwd": str(nested_dir)})
    assert not ctx_res.is_error, ctx_res.content
    ctx = json.loads(ctx_res.content[0].text)
    assert ctx["matched"] is True
    assert ctx["partial"] is True and ctx["diagnostics"] == {"invalid": 1}
    assert ctx["project"]["id"] == "prj.demo-app"
    assert [r["id"] for r in ctx["records"]] == ["kno.demo-arch", "exp.demo-pitfall"]
    assert [r["status"] for r in ctx["records"]] == ["active", "draft"]
    assert len(ctx["skills"]) == 1
    assert ctx["skills"][0]["name"] == "demo-build"
    assert "How to build Demo App: run tests, check lint." in ctx["skills"][0]["description"]
    assert ctx["skills"][0]["clients"] == ["antigravity", "claude", "codex"]
    entry_map = {e["path"]: e["status"] for e in ctx["entry_files"]}
    assert entry_map == {
        "AGENTS.md": "ok",
        "CLAUDE.md": "ok",
        ".agents/skills": "ok",
        ".claude/skills": "ok",
    }

    brief_res = call_mcp(brain_root, "brain_project_context", {"cwd": str(nested_dir), "compact": True})
    assert not brief_res.is_error, brief_res.content
    brief = json.loads(brief_res.content[0].text)
    cli = run_cli("project", "context", "demo-app", "--root", brain_root, "--compact", "--format", "json")
    assert cli.returncode == 0, cli.stderr
    assert json.loads(cli.stdout) == brief
    assert brief["matched"] and brief["compact"]
    assert brief["authority_note"] == ctx["authority_note"]
    assert brief["partial"] and brief["diagnostics"] == {"invalid": 1}
    assert brief["project"]["id"] == "prj.demo-app" and "body" not in brief["project"]
    assert brief["records_total"] == 2
    assert [(r["id"], r["status"]) for r in brief["records"]] == [
        ("kno.demo-arch", "active"), ("exp.demo-pitfall", "draft")
    ]
    assert all("snippet" not in r for r in brief["records"])
    assert brief["skills"] == [{"name": "demo-build", "path": ".agents/skills/demo-build/SKILL.md"}]
    assert "entry_files" not in brief

    # 4. 校验未注册路径返回结构化提示，不报错崩溃
    unmatched_res = call_mcp(brain_root, "brain_project_context", {"cwd": str(tmp_path / "other")})
    assert not unmatched_res.is_error
    unmatched = json.loads(unmatched_res.content[0].text)
    assert unmatched["matched"] is False
    assert [p["id"] for p in unmatched["available_projects"]] == ["prj.demo-app"]
