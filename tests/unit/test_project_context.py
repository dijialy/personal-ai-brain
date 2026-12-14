"""测试项目上下文聚合、路径匹配、技能发现与 project CLI（list/context）。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from brainkit.mcp.records import ReadError, SearchableRecord
from brainkit.project import (
    build_project_context,
    discover_project_skills,
    list_projects,
    match_project_by_cwd,
)
from brainkit.project.cli import main as project_main
from brainkit.project.context import is_subpath, normalize_fs_path
from brainkit.project.sync import KH_GENERATED_MARK, sync_project
from tests.acceptance._util import REPO, mini_registry, record, record_path, write


def _junction(link: Path, dest: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(dest)], check=True, capture_output=True)
    else:
        link.symlink_to(dest, target_is_directory=True)


def _prj_rec(slug: str, root: str | None, *, status: str = "active") -> SearchableRecord:
    return SearchableRecord(
        id=f"prj.{slug}",
        type="project",
        title=f"Project {slug}",
        status=status,
        updated="2026-12-02",
        projects=(),
        tags=(),
        path=f"brain/projects/{slug}.md",
        body="项目说明。",
        root=root,
    )


def test_normalize_fs_path_and_is_subpath(tmp_path):
    proj = tmp_path / "Brain"
    proj_sibling = tmp_path / "Brain2"
    nested = proj / "sub" / "deep"

    norm_proj = normalize_fs_path(str(proj) + os.sep)
    assert norm_proj == normalize_fs_path(str(proj))
    assert is_subpath(norm_proj, norm_proj)
    assert is_subpath(normalize_fs_path(str(nested)), norm_proj)
    assert not is_subpath(normalize_fs_path(str(proj_sibling)), norm_proj)
    assert not is_subpath("", norm_proj)
    assert not is_subpath(norm_proj, "")

    if os.name == "nt":
        drive_root = normalize_fs_path("E:/")
        assert drive_root == "e:\\"
        assert is_subpath(normalize_fs_path("e:\\Brain"), drive_root)
        assert not is_subpath(normalize_fs_path("d:\\Brain"), drive_root)
        assert normalize_fs_path("E:/Brain/") == normalize_fs_path("e:\\brain")


def test_match_project_by_cwd_precedence(tmp_path):
    parent = tmp_path / "workspace"
    child = parent / "subapp"
    sibling = tmp_path / "workspace2"
    deep = child / "src"

    projects = [
        _prj_rec("parent-active", str(parent), status="active"),
        _prj_rec("child-draft", str(child), status="draft"),
        _prj_rec("child-active", str(child), status="active"),
        _prj_rec("child-aaa-active", str(child), status="active"),
        _prj_rec("child-deprecated", str(deep), status="deprecated"),
        _prj_rec("no-root", None, status="active"),
    ]

    # 最长路径优先（跳过 deprecated），同路径 active 优先于 draft，再按 id 升序。
    matched = match_project_by_cwd(projects, str(deep))
    assert matched is not None and matched.id == "prj.child-aaa-active"

    # draft 子目录仍优先于 active 父目录。
    matched_draft = match_project_by_cwd(
        [_prj_rec("parent-active", str(parent), status="active"), _prj_rec("child-draft", str(child), status="draft")],
        str(deep),
    )
    assert matched_draft is not None and matched_draft.id == "prj.child-draft"

    # 仅同前缀兄弟目录绝不误匹配。
    assert match_project_by_cwd(projects, str(sibling)) is None


def test_discover_project_skills_sources_clients_and_fallbacks(tmp_path):
    proj = tmp_path / "demo"
    write(
        proj,
        ".agents/skills/shared/SKILL.md",
        "---\nname: shared-skill\ndescription: 共享技能\n---\n正文\n",
    )
    write(
        proj,
        ".claude/skills/shared/SKILL.md",
        "---\nname: shared-skill\ndescription: 共享技能\n---\n桥接\n",
    )
    write(
        proj,
        ".agents/skills/codex-only/SKILL.md",
        "\ufeff---\r\nname: codex-only\r\ndescription: 仅规范源\r\n---\r\n正文\r\n",
    )
    write(
        proj,
        ".agents/skills/malformed/SKILL.md",
        "---\nname: [broken\ndescription: a: b: c\n---\n正文\n",
    )
    write(proj, ".agents/skills/no-fm/SKILL.md", "# 无 frontmatter\n")
    write(proj, ".agents/skills/bad-utf8/SKILL.md", b"\xff\xfe\x00invalid")
    write(
        proj,
        ".claude/skills/claude-orphan/SKILL.md",
        "---\nname: claude-orphan\ndescription: 仅 Claude\n---\n正文\n",
    )
    write(
        proj,
        ".gemini/skills/gemini-orphan/SKILL.md",
        "---\nname: gemini-orphan\ndescription: 仅 Gemini\n---\n正文\n",
    )

    # 外部联接目录必须跳过，不跟随。
    external = tmp_path / "external-skill"
    write(external, "SKILL.md", "---\nname: evil\ndescription: 外部\n---\n")
    _junction(proj / ".agents/skills/evil-link", external)

    skills = discover_project_skills(proj)
    by_path = {s.path: s for s in skills}

    assert set(by_path) == {
        ".agents/skills/bad-utf8/SKILL.md",
        ".agents/skills/codex-only/SKILL.md",
        ".agents/skills/malformed/SKILL.md",
        ".agents/skills/no-fm/SKILL.md",
        ".agents/skills/shared/SKILL.md",
        ".claude/skills/claude-orphan/SKILL.md",
        ".gemini/skills/gemini-orphan/SKILL.md",
    }

    assert by_path[".agents/skills/shared/SKILL.md"].name == "shared-skill"
    assert by_path[".agents/skills/shared/SKILL.md"].description == "共享技能"
    assert by_path[".agents/skills/shared/SKILL.md"].source == "agents"
    assert by_path[".agents/skills/shared/SKILL.md"].clients == ("antigravity", "claude", "codex")

    assert by_path[".agents/skills/codex-only/SKILL.md"].clients == ("antigravity", "codex")
    assert by_path[".agents/skills/malformed/SKILL.md"].name == "malformed"
    assert by_path[".agents/skills/malformed/SKILL.md"].description == ""
    assert by_path[".agents/skills/no-fm/SKILL.md"].name == "no-fm"
    assert by_path[".agents/skills/bad-utf8/SKILL.md"].name == "bad-utf8"

    assert by_path[".claude/skills/claude-orphan/SKILL.md"].source == "claude-only"
    assert by_path[".claude/skills/claude-orphan/SKILL.md"].clients == ("claude",)
    assert by_path[".gemini/skills/gemini-orphan/SKILL.md"].source == "gemini-only"
    assert by_path[".gemini/skills/gemini-orphan/SKILL.md"].clients == ("antigravity", "gemini")

    # 不存在或项目根本身是联接时安全返回空元组。
    assert discover_project_skills(tmp_path / "absent") == ()
    linked_root = tmp_path / "linked-proj"
    _junction(linked_root, proj)
    assert discover_project_skills(linked_root) == ()


def test_discover_project_skills_with_agents_bridge(tmp_path):
    proj = tmp_path / "repo"
    for name in ("sample-build", "sample-code", "sample-verify"):
        write(
            proj,
            f".agents/skills/{name}/SKILL.md",
            f"---\nname: {name}\ndescription: {name} skill\n---\n正文\n",
        )
        write(
            proj,
            f".claude/skills/{name}/SKILL.md",
            f"---\nname: {name}\ndescription: {name} bridge\n---\n@../../../.agents/skills/{name}/SKILL.md\n",
        )
    skills = discover_project_skills(proj)
    names = {s.name for s in skills}
    assert {"sample-build", "sample-code", "sample-verify"}.issubset(names)
    for skill in skills:
        if skill.name in {"sample-build", "sample-code", "sample-verify"}:
            assert skill.source == "agents"
            assert skill.description
            assert skill.clients == ("antigravity", "claude", "codex")


def test_discover_project_skills_unquoted_colon_fallback_and_short_path(tmp_path):
    from tempfile import TemporaryDirectory

    proj = tmp_path / "unquoted"
    write(
        proj,
        ".agents/skills/real-skill/SKILL.md",
        "---\nname: real-skill\ndescription: How to build App: run tests, check lint.\n---\n正文\n",
    )
    skills = discover_project_skills(proj)
    assert len(skills) == 1
    assert skills[0].name == "real-skill"
    assert skills[0].description == "How to build App: run tests, check lint."

    with TemporaryDirectory(prefix="brain-shortpath-") as raw_tmp:
        resolved = Path(raw_tmp).resolve()
        nested_raw = Path(raw_tmp) / "sub" / "dir"
        nested_raw.mkdir(parents=True)
        prj = _prj_rec("tmp", str(resolved))
        matched = match_project_by_cwd([prj], str(nested_raw))
        assert matched is not None and matched.id == "prj.tmp"


def test_list_projects_counts_sorting_and_diagnostics(tmp_path):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    proj_a = tmp_path / "proj-a"
    write(proj_a, ".agents/skills/s1/SKILL.md", "---\nname: s1\ndescription: d1\n---\nbody\n")
    missing_dir = tmp_path / "does-not-exist"

    write(brain, record_path("zeta", "project"), record("zeta", "project", status="active", root=str(proj_a)))
    write(
        brain,
        record_path("alpha", "project"),
        record("alpha", "project", status="draft", root=str(missing_dir)),
    )
    write(
        brain,
        record_path("old", "project"),
        record("old", "project", status="deprecated", deprecated_reason="归档", root=str(proj_a)),
    )
    write(brain, record_path("r1"), record("r1", status="active", projects=["prj.zeta"]))
    write(brain, record_path("r2"), record("r2", status="draft", projects=["prj.zeta"]))
    write(
        brain,
        record_path("r3"),
        record("r3", status="deprecated", deprecated_reason="过时", projects=["prj.zeta"]),
    )
    # 损坏记录应隔离到 diagnostics，不影响有效项目汇总。
    write(brain, "brain/memory/broken.md", "不是合法 frontmatter\n")

    res = list_projects(brain)
    assert [p["id"] for p in res["projects"]] == ["prj.zeta", "prj.alpha"]
    zeta, alpha = res["projects"]
    assert zeta["record_count"] == 2
    assert zeta["active_count"] == 1
    assert zeta["draft_count"] == 1
    assert zeta["root_exists"] is True
    assert zeta["skill_count"] == 1

    assert alpha["record_count"] == 0
    assert alpha["root_exists"] is False
    assert alpha["skill_count"] == 0

    assert res["partial"] is True
    assert res["diagnostics"] == {"invalid": 1}


def test_list_counts_shared_records_once_and_skills_without_reading_bodies(tmp_path, monkeypatch):
    brain = tmp_path / "brain-repo"
    proj = tmp_path / "demo"
    write(proj, ".agents/skills/common/SKILL.md", "# Common")
    write(proj, ".claude/skills/common/SKILL.md", "# Bridge")
    write(proj, ".gemini/skills/extra/SKILL.md", "# Extra")
    for slug in ("one", "two"):
        write(brain, record_path(slug, "project"), record(slug, "project", root=str(proj)))
    write(brain, record_path("both"), record("both", projects=["prj.one", "prj.two", "prj.one"]))
    original = Path.read_bytes

    def read_record(path):
        assert path.name != "SKILL.md", "统计技能数量无需读取技能正文"
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", read_record)
        summaries = list_projects(brain)["projects"]
    assert [(p["id"], p["record_count"], p["skill_count"]) for p in summaries] == [
        ("prj.one", 1, 2),
        ("prj.two", 1, 2),
    ]
    for slug in ("one", "two"):
        ctx = build_project_context(brain, project=slug)
        assert [r["id"] for r in ctx["records"]] == ["mem.both"]
        assert len(ctx["skills"]) == 2


def test_build_project_context_sorting_filtering_limits_and_entry_files(tmp_path):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    proj = tmp_path / "app"
    write(proj, "AGENTS.md", "# Rules\n")
    write(proj, "CLAUDE.md", "@AGENTS.md\n")
    write(proj, ".agents/skills/s1/SKILL.md", "---\nname: s1\ndescription: 技能一\n---\nbody\n")
    write(
        proj,
        ".claude/skills/s1/SKILL.md",
        f"---\nname: s1\ndescription: 技能一\n---\n{KH_GENERATED_MARK} -->\nbody\n",
    )

    write(brain, record_path("app", "project"), record("app", "project", title="应用项目", root=str(proj)))
    write(
        brain,
        record_path("old-app", "project"),
        record("old-app", "project", status="deprecated", deprecated_reason="废弃", root=str(proj)),
    )

    long_body = "\n  " + ("甲" * 300) + "  \n"
    write(
        brain,
        record_path("act-old"),
        record("act-old", status="active", updated="2026-12-01", projects=["prj.app"], body=long_body),
    )
    write(
        brain,
        record_path("act-new"),
        record("act-new", status="active", updated="2026-12-03", projects=["prj.app"], tags=["core"]),
    )
    write(
        brain,
        record_path("act-nodate"),
        record("act-nodate", status="active", updated=None, projects=["prj.app"]),
    )
    write(
        brain,
        record_path("drf-new"),
        record("drf-new", status="draft", updated="2026-12-05", projects=["prj.app"]),
    )
    write(
        brain,
        record_path("dep-rec"),
        record(
            "dep-rec",
            status="deprecated",
            deprecated_reason="废除",
            updated="2026-12-06",
            projects=["prj.app"],
        ),
    )

    # 参数校验
    with pytest.raises(ValueError, match="limit 必须大于零"):
        build_project_context(brain, project="app", limit=0)
    with pytest.raises(ValueError, match="请提供 project 或 cwd 参数"):
        build_project_context(brain)
    with pytest.raises(ReadError, match="未找到项目记录"):
        build_project_context(brain, project="prj.old-app")

    # 裸 slug 查询 + 默认 include_drafts=True
    ctx = build_project_context(brain, project="app")
    assert ctx["matched"] is True
    assert "分量优先级" in ctx["authority_note"]
    assert ctx["project"]["id"] == "prj.app"
    assert ctx["project"]["root_exists"] is True
    assert ctx["records_total"] == 4
    assert [r["id"] for r in ctx["records"]] == [
        "mem.act-new",
        "mem.act-old",
        "mem.act-nodate",
        "mem.drf-new",
    ]
    old_row = next(r for r in ctx["records"] if r["id"] == "mem.act-old")
    assert len(old_row["snippet"]) == 240
    assert not old_row["snippet"].startswith((" ", "\n"))

    assert [(e["path"], e["status"]) for e in ctx["entry_files"]] == [
        ("AGENTS.md", "ok"),
        ("CLAUDE.md", "ok"),
        (".agents/skills", "ok"),
        (".claude/skills", "ok"),
    ]
    assert len(ctx["skills"]) == 1 and ctx["skills"][0]["clients"] == ["antigravity", "claude", "codex"]

    # include_drafts=False 仅返回 active
    ctx_active = build_project_context(brain, cwd=str(proj / "src"), include_drafts=False, limit=2)
    assert ctx_active["records_total"] == 3
    assert [r["id"] for r in ctx_active["records"]] == ["mem.act-new", "mem.act-old"]
    brief = build_project_context(brain, project="app", include_drafts=False, limit=1, compact=True)
    assert brief["records_total"] == 3
    assert [r["id"] for r in brief["records"]] == ["mem.act-new"]
    assert "body" in ctx["project"] and "compact" not in ctx

    # 未匹配 cwd 返回引导提示
    unmatched = build_project_context(brain, cwd=str(tmp_path / "other"))
    assert unmatched["matched"] is False
    assert [p["id"] for p in unmatched["available_projects"]] == ["prj.app"]
    assert "brainkit project init" in unmatched["hint"]
    brief_miss = build_project_context(brain, cwd=str(tmp_path / "other"), compact=True)
    assert not brief_miss["matched"] and "available_projects" not in brief_miss
    assert brief_miss["available_projects_total"] == 1
    assert brief_miss["hint"] == unmatched["hint"]

    # limit 上限 50
    for idx in range(55):
        write(brain, record_path(f"bulk-{idx:02d}"), record(f"bulk-{idx:02d}", projects=["prj.app"]))
    capped = build_project_context(brain, project="prj.app", limit=100)
    assert len(capped["records"]) == 50
    assert capped["records_total"] == 59


def test_entry_files_reflect_sync_stale_and_missing_states(tmp_path):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    proj = tmp_path / "proj"
    write(proj, "AGENTS.md", "# Rules\n")
    write(proj, ".agents/skills/s1/SKILL.md", "---\nname: s1\ndescription: v1\n---\nbody v1\n")
    write(brain, record_path("proj", "project"), record("proj", "project", root=str(proj)))

    ctx1 = build_project_context(brain, project="proj")
    status1 = {e["path"]: e["status"] for e in ctx1["entry_files"]}
    assert status1 == {
        "AGENTS.md": "ok",
        "CLAUDE.md": "missing",
        ".agents/skills": "ok",
        ".claude/skills": "missing",
    }

    sync_project(proj, write=True)
    ctx2 = build_project_context(brain, project="proj")
    assert {e["path"]: e["status"] for e in ctx2["entry_files"]} == {
        "AGENTS.md": "ok",
        "CLAUDE.md": "ok",
        ".agents/skills": "ok",
        ".claude/skills": "ok",
    }

    # 源 skill 更新后，.claude/skills 状态变为 stale
    write(proj, ".agents/skills/s1/SKILL.md", "---\nname: s1\ndescription: v2\n---\nbody v2\n")
    ctx3 = build_project_context(brain, project="proj")
    assert {e["path"]: e["status"] for e in ctx3["entry_files"]}[".claude/skills"] == "stale"

    # 项目含非 UTF-8 技能文件时，build_project_context 不崩溃
    write(proj, ".agents/skills/corrupt/SKILL.md", b"\xff\xfeinvalid")
    ctx4 = build_project_context(brain, project="proj")
    assert ctx4["matched"] is True
    assert any(s["name"] == "corrupt" and s["description"] == "" for s in ctx4["skills"])


def test_cli_list_and_context(tmp_path, capsys, monkeypatch):
    brain = tmp_path / "brain-repo"
    mini_registry(brain, "REC-", "FMT-")
    write(brain, "brain.toml", "")
    proj = tmp_path / "my-proj"
    proj.mkdir()
    write(brain, record_path("my-proj", "project"), record("my-proj", "project", root=str(proj)))
    write(brain, record_path("m1"), record("m1", status="draft", projects=["prj.my-proj"]))

    assert project_main(["list", "--root", str(brain), "--format", "json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [p["id"] for p in listed["projects"]] == ["prj.my-proj"]

    assert project_main(["list", "--root", str(brain), "--format", "text"]) == 0
    assert "prj.my-proj" in capsys.readouterr().out

    # 裸 slug 与 --no-drafts
    assert project_main(["context", "my-proj", "--root", str(brain), "--no-drafts", "--format", "json"]) == 0
    ctx = json.loads(capsys.readouterr().out)
    assert ctx["matched"] is True and ctx["records"] == []

    # 通过当前目录匹配
    monkeypatch.chdir(proj)
    assert project_main(["context", "--root", str(brain), "--format", "json"]) == 0
    ctx_cwd = json.loads(capsys.readouterr().out)
    assert ctx_cwd["matched"] is True and len(ctx_cwd["records"]) == 1

    # 显式不存在的 prj.* 返回 2
    assert project_main(["context", "prj.absent", "--root", str(brain)]) == 2
    assert "未找到项目记录" in capsys.readouterr().err
