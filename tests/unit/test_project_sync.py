"""测试项目级桥接同步、项目初始化注册与 project CLI（sync/init）。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from brainkit.frontmatter import parse_document
from brainkit.mcp.tx import PublishUnavailableError, write_lock
from brainkit.project import build_project_context, init_project_record, list_projects, sync_project
from brainkit.project.cli import main as project_main
from brainkit.project.sync import (
    BRAIN_SKILL_MARK_PREFIX,
    KH_GENERATED_MARK,
    render_claude_skill_bridge,
    slugify_project_name,
)
from tests.acceptance._util import REPO, mini_registry, run_cli, write


def _junction(link: Path, dest: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(dest)], check=True, capture_output=True)
    else:
        link.symlink_to(dest, target_is_directory=True)


def _by_key(items: list[dict]) -> dict[tuple[str, str], str]:
    return {(item["kind"], item["name"]): item["status"] for item in items}


def test_render_claude_skill_bridge_normalization_and_fallback():
    lf_src = b"---\nname: demo\ndescription: How to test: with colon\n---\n# Demo\nBody\n"
    crlf_bom_src = b"\xef\xbb\xbf" + lf_src.replace(b"\n", b"\r\n")

    rendered_lf = render_claude_skill_bridge("demo", lf_src)
    rendered_crlf = render_claude_skill_bridge("demo", crlf_bom_src)

    assert rendered_lf == rendered_crlf
    assert b"\r" not in rendered_lf
    assert not rendered_lf.startswith(b"\xef\xbb\xbf")
    text = rendered_lf.decode("utf-8")
    assert "description: How to test: with colon" in text
    assert f"{BRAIN_SKILL_MARK_PREFIX} source=.agents/skills/demo sha256=" in text
    assert ".agents/skills/demo/SKILL.md" in text

    # 无 frontmatter 时自动合成最小 frontmatter
    no_fm = render_claude_skill_bridge("bare", b"# Just markdown\n").decode("utf-8")
    assert no_fm.startswith("---\nname: bare\ndescription: Project skill bare\n---\n")


def test_sync_project_claude_md_states(tmp_path):
    proj = tmp_path / "p1"
    proj.mkdir()

    # 无 AGENTS.md -> skipped_no_agents，不创建 CLAUDE.md
    assert _by_key(sync_project(proj, write=False)) == {("rules_bridge", "CLAUDE.md"): "skipped_no_agents"}
    assert _by_key(sync_project(proj, write=True)) == {("rules_bridge", "CLAUDE.md"): "skipped_no_agents"}
    assert not (proj / "CLAUDE.md").exists()

    # 有 AGENTS.md、无 CLAUDE.md -> missing -> write 后 ok
    write(proj, "AGENTS.md", "# Project Rules\n")
    assert _by_key(sync_project(proj, write=False)) == {("rules_bridge", "CLAUDE.md"): "missing"}
    assert _by_key(sync_project(proj, write=True)) == {("rules_bridge", "CLAUDE.md"): "ok"}
    assert (proj / "CLAUDE.md").read_bytes() == b"@AGENTS.md\n"

    # 包含 @AGENTS.md 及附加内容 -> ok，且原样保留
    custom_with_ref = b"@AGENTS.md\n\nExtra Claude note\n"
    write(proj, "CLAUDE.md", custom_with_ref)
    assert _by_key(sync_project(proj, write=True)) == {("rules_bridge", "CLAUDE.md"): "ok"}
    assert (proj / "CLAUDE.md").read_bytes() == custom_with_ref

    # 手写 CLAUDE.md 不含 @AGENTS.md -> unmanaged / write 时 refused，绝不覆盖
    handwritten = b"# Hand-written Claude rules\n"
    write(proj, "CLAUDE.md", handwritten)
    assert _by_key(sync_project(proj, write=False)) == {("rules_bridge", "CLAUDE.md"): "unmanaged"}
    assert _by_key(sync_project(proj, write=True)) == {("rules_bridge", "CLAUDE.md"): "refused"}
    assert (proj / "CLAUDE.md").read_bytes() == handwritten


def test_sync_project_skills_lifecycle_and_safety(tmp_path):
    proj = tmp_path / "p2"
    write(proj, "AGENTS.md", "# Rules\n")
    write(proj, "CLAUDE.md", "@AGENTS.md\n")

    # 1) 正常技能：missing -> ok -> stale -> ok -> drift (refused) -> orphan (保留不删)
    write(proj, ".agents/skills/alpha/SKILL.md", "---\nname: alpha\ndescription: v1\n---\nbody v1\n")
    # 2) kh 托管技能：始终 ok，绝不覆盖
    write(proj, ".agents/skills/kh-skill/SKILL.md", "---\nname: kh-skill\ndescription: kh\n---\nbody\n")
    kh_bytes = (
        f"---\nname: kh-skill\ndescription: kh\n---\n\n{KH_GENERATED_MARK} lintctl claude-skills -->\n\nBody.\n"
    ).encode()
    write(proj, ".claude/skills/kh-skill/SKILL.md", kh_bytes)
    # 3) 手写同名技能：unmanaged -> write 时 refused，绝不覆盖
    write(proj, ".agents/skills/manual/SKILL.md", "---\nname: manual\ndescription: m\n---\nbody\n")
    manual_bytes = b"---\nname: manual\ndescription: custom\n---\nHand-written\n"
    write(proj, ".claude/skills/manual/SKILL.md", manual_bytes)
    # 4) 仅存在于 .claude/skills 的手写技能：不是 orphan，忽略不碰
    pure_claude = b"---\nname: local-only\ndescription: local\n---\nLocal\n"
    write(proj, ".claude/skills/local-only/SKILL.md", pure_claude)

    check1 = _by_key(sync_project(proj, write=False))
    assert check1 == {
        ("rules_bridge", "CLAUDE.md"): "ok",
        ("skill_bridge", "alpha"): "missing",
        ("skill_bridge", "kh-skill"): "ok",
        ("skill_bridge", "manual"): "unmanaged",
    }

    write1 = _by_key(sync_project(proj, write=True))
    assert write1 == {
        ("rules_bridge", "CLAUDE.md"): "ok",
        ("skill_bridge", "alpha"): "ok",
        ("skill_bridge", "kh-skill"): "ok",
        ("skill_bridge", "manual"): "refused",
    }
    assert (proj / ".claude/skills/kh-skill/SKILL.md").read_bytes() == kh_bytes
    assert (proj / ".claude/skills/manual/SKILL.md").read_bytes() == manual_bytes
    assert (proj / ".claude/skills/local-only/SKILL.md").read_bytes() == pure_claude

    # 更新源 skill（含 frontmatter 与正文）-> stale -> write 自动更新为 ok
    write(proj, ".agents/skills/alpha/SKILL.md", "---\nname: alpha\ndescription: v2\n---\nbody v2\n")
    assert _by_key(sync_project(proj, write=False))[("skill_bridge", "alpha")] == "stale"
    assert _by_key(sync_project(proj, write=True))[("skill_bridge", "alpha")] == "ok"
    assert b"description: v2" in (proj / ".claude/skills/alpha/SKILL.md").read_bytes()

    # 手改桥接正文 -> drift -> write 拒绝覆盖
    drifted = (proj / ".claude/skills/alpha/SKILL.md").read_bytes() + b"\nManual edit\n"
    write(proj, ".claude/skills/alpha/SKILL.md", drifted)
    assert _by_key(sync_project(proj, write=False))[("skill_bridge", "alpha")] == "drift"
    assert _by_key(sync_project(proj, write=True))[("skill_bridge", "alpha")] == "refused"
    assert (proj / ".claude/skills/alpha/SKILL.md").read_bytes() == drifted

    # 恢复后，手改桥接 frontmatter（源未变）-> drift -> refused
    write(
        proj,
        ".claude/skills/alpha/SKILL.md",
        render_claude_skill_bridge("alpha", (proj / ".agents/skills/alpha/SKILL.md").read_bytes()),
    )
    assert _by_key(sync_project(proj, write=False))[("skill_bridge", "alpha")] == "ok"
    fm_edited = (proj / ".claude/skills/alpha/SKILL.md").read_bytes().replace(b"v2", b"hacked")
    write(proj, ".claude/skills/alpha/SKILL.md", fm_edited)
    assert _by_key(sync_project(proj, write=False))[("skill_bridge", "alpha")] == "drift"
    assert _by_key(sync_project(proj, write=True))[("skill_bridge", "alpha")] == "refused"

    # 删除源技能（通过改名模拟移除）-> orphan，报告但绝不删除
    (proj / ".agents/skills/alpha").rename(tmp_path / "removed-alpha")
    orphan_bytes = (proj / ".claude/skills/alpha/SKILL.md").read_bytes()
    assert _by_key(sync_project(proj, write=False))[("skill_bridge", "alpha")] == "orphan"
    assert _by_key(sync_project(proj, write=True))[("skill_bridge", "alpha")] == "orphan"
    assert (proj / ".claude/skills/alpha/SKILL.md").read_bytes() == orphan_bytes


def test_sync_project_refuses_links_and_junctions(tmp_path):
    proj = tmp_path / "proj"
    write(proj, "AGENTS.md", "# Rules\n")
    write(proj, ".agents/skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nbody\n")

    # 1) 项目根本身是联接 -> 直接报错
    linked_root = tmp_path / "linked-root"
    _junction(linked_root, proj)
    with pytest.raises(ValueError, match="链接|联接"):
        sync_project(linked_root, write=False)

    # 2) .claude 目录指向外部联接 -> 拒绝写入外部目录
    external = tmp_path / "external"
    external.mkdir()
    _junction(proj / ".claude", external)
    assert _by_key(sync_project(proj, write=False))[("skill_bridge", "demo")] == "unmanaged"
    assert _by_key(sync_project(proj, write=True))[("skill_bridge", "demo")] == "refused"
    assert list(external.iterdir()) == []

    # 3) 源 .agents/skills 下包含外部联接技能 -> 跳过不跟随
    proj2 = tmp_path / "proj2"
    write(proj2, "AGENTS.md", "# Rules\n")
    ext_skill = tmp_path / "ext-skill"
    write(ext_skill, "SKILL.md", "---\nname: ext\ndescription: ext\n---\nbody\n")
    _junction(proj2 / ".agents/skills/ext", ext_skill)
    items = sync_project(proj2, write=True)
    assert ("skill_bridge", "ext") not in _by_key(items)
    assert not (proj2 / ".claude/skills/ext").exists()

    # 4) 目标父路径为普通文件冲突 -> 安全拒绝，不崩溃
    proj3 = tmp_path / "proj3"
    write(proj3, "AGENTS.md", "# Rules\n")
    write(proj3, ".agents/skills/demo/SKILL.md", "---\nname: demo\ndescription: d\n---\nbody\n")
    write(proj3, ".claude/skills/demo", "not a directory\n")
    assert _by_key(sync_project(proj3, write=False))[("skill_bridge", "demo")] == "unmanaged"
    assert _by_key(sync_project(proj3, write=True))[("skill_bridge", "demo")] == "refused"


def test_sync_project_on_real_brain_repo_is_all_ok():
    items = sync_project(REPO, write=False)
    assert items
    assert all(item["status"] in ("ok", "orphan", "skipped_no_agents") for item in items)


def test_slugify_project_name():
    assert slugify_project_name("My_Project 2026!") == "my-project-2026"
    assert slugify_project_name("  ---Foo...Bar---  ") == "foo-bar"
    long_slug = slugify_project_name("a" * 63 + "-bbb")
    assert len(long_slug) == 63 and not long_slug.endswith("-")
    with pytest.raises(ValueError):
        slugify_project_name("中文名称")
    with pytest.raises(ValueError):
        slugify_project_name("   ---   ")


def test_init_project_record_and_roundtrip(tmp_path):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    proj = tmp_path / "My_Cool_App"
    write(proj, "README.md", "```bash\n# not heading\n```\n\n# Cool App 控制台\n正文\n")
    write(proj, "AGENTS.md", "# Rules\n")
    write(proj, "src/main.py", "print('ok')\n")
    write(proj, ".agents/skills/deploy/SKILL.md", "---\nname: deploy\ndescription: 部署\n---\nbody\n")

    created = init_project_record(brain, proj)
    assert created == {
        "id": "prj.my-cool-app",
        "path": "brain/projects/my-cool-app.md",
        "root": str(proj.resolve()),
        "status": "draft",
    }

    dest = brain / created["path"]
    raw = dest.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and b"\r" not in raw
    doc = parse_document(raw.decode("utf-8"))
    assert doc.error is None and doc.data is not None
    assert doc.data["id"] == "prj.my-cool-app"
    assert doc.data["type"] == "project"
    assert doc.data["title"] == "Cool App 控制台"
    assert doc.data["status"] == "draft"
    assert doc.data["confidence"] == "unverified"
    assert doc.data["root"] == str(proj.resolve())
    assert "src" in doc.body and "deploy" in doc.body and "AGENTS.md：存在" in doc.body

    # 拒绝覆盖已有项目记录
    with pytest.raises(ValueError, match="已存在"):
        init_project_record(brain, proj)
    assert dest.read_bytes() == raw

    # 注册后立即可被 list_projects 与 build_project_context 发现
    listed = list_projects(brain)
    assert [p["id"] for p in listed["projects"]] == ["prj.my-cool-app"]
    ctx = build_project_context(brain, cwd=str(proj / "src"))
    assert ctx["matched"] is True and ctx["project"]["id"] == "prj.my-cool-app"

    # 自定义 slug / title / active 状态
    proj2 = tmp_path / "另一个项目"
    proj2.mkdir()
    created2 = init_project_record(brain, proj2, slug="custom-app", title="自定义标题", status="active")
    assert created2["id"] == "prj.custom-app" and created2["status"] == "active"
    doc2 = parse_document((brain / created2["path"]).read_bytes().decode("utf-8"))
    assert doc2.data is not None and doc2.data["confidence"] == "verified"

    # 非法 status / 联接目录均拒绝
    with pytest.raises(ValueError, match="status"):
        init_project_record(brain, proj2, slug="bad-st", status="deprecated")
    linked_proj = tmp_path / "linked-p"
    _junction(linked_proj, proj2)
    with pytest.raises(ValueError, match="链接|联接"):
        init_project_record(brain, linked_proj, slug="from-link")


def test_project_init_respects_other_process_write_lock(tmp_path):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    proj = tmp_path / "locked"
    proj.mkdir()
    args = ("project", "init", proj, "--root", brain)
    with write_lock(brain):
        blocked = run_cli(*args)
        assert blocked.returncode == 2 and "写锁" in blocked.stderr
        assert not (brain / "brain/projects/locked.md").exists()
    assert run_cli(*args).returncode == 0
    assert build_project_context(brain, cwd=str(proj))["project"]["id"] == "prj.locked"


def test_project_init_never_publishes_on_flush_error(tmp_path, monkeypatch):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    proj = tmp_path / "incomplete"
    proj.mkdir()

    def fail_flush(fd):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail_flush)
    with pytest.raises(PublishUnavailableError):
        init_project_record(brain, proj)
    assert list((brain / "brain/projects").glob("*")) == []


def test_cli_sync_and_init(tmp_path, capsys):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    proj = tmp_path / "cli-demo"
    write(proj, "AGENTS.md", "# Rules\n")
    write(proj, ".agents/skills/s1/SKILL.md", "---\nname: s1\ndescription: d1\n---\nbody\n")

    # sync --check 发现缺失 -> 退出码 1
    assert project_main(["sync", str(proj), "--check", "--format", "json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["version"] == 1
    assert _by_key(data["items"]) == {
        ("rules_bridge", "CLAUDE.md"): "missing",
        ("skill_bridge", "s1"): "missing",
    }

    # sync --write 修复 -> 退出码 0
    assert project_main(["sync", str(proj), "--write", "--format", "text"]) == 0
    out = capsys.readouterr().out
    assert "ok rules_bridge CLAUDE.md" in out and "ok skill_bridge s1" in out

    # sync --check 再次检查 -> 退出码 0
    assert project_main(["sync", str(proj), "--check"]) == 0
    capsys.readouterr()

    # init 成功返回 0，重复注册返回 2
    assert project_main(["init", str(proj), "--root", str(brain), "--format", "json"]) == 0
    init_res = json.loads(capsys.readouterr().out)
    assert init_res["id"] == "prj.cli-demo"

    assert project_main(["init", str(proj), "--root", str(brain)]) == 2
    assert "项目操作失败" in capsys.readouterr().err
