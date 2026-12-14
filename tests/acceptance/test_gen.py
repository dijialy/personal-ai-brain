"""T04 验收：生成器 gen --check / --write（AC8）。规格见 docs/spec/04-distribution.md。"""

from __future__ import annotations

import hashlib
import json
import re

from tests.acceptance._util import run_cli, run_rule, write

TOML = """[targets.claude]
rules_file = "~/.claude/CLAUDE.md"
skills_dir = "~/.claude/skills"

[targets.codex]
rules_file = "~/.codex/AGENTS.md"
skills_dir = ""
"""


def setup(tmp_path):
    root, home = tmp_path / "repo", tmp_path / "home"
    write(root, "brain.toml", TOML)
    write(root, "brain/rules/global/10-alpha.md", "---\ntitle: 甲规则\n---\n- 甲的内容\n")
    write(
        root, "brain/rules/global/20-beta.md", "---\ntitle: 乙规则\ntargets: [codex]\n---\n\n- 乙的内容\n\n"
    )
    write(root, "brain/skills/demo/SKILL.md", "---\nname: demo\ndescription: 演示\n---\n\n演示正文\n")
    home.mkdir()
    return root, home


def gen(root, home, *args):
    r = run_cli("gen", "--root", root, "--target-root", home, "--format", "json", *args)
    data = json.loads(r.stdout) if r.stdout.strip() else None
    return r, data


def status(data):
    return {(i["target"], i["kind"], i["name"]): i["status"] for i in data["items"]}


def test_check_reports_missing(tmp_path):
    root, home = setup(tmp_path)
    r, data = gen(root, home, "--check")
    assert r.returncode == 1
    assert data["version"] == 1
    assert status(data) == {
        ("claude", "rules", None): "missing",
        ("claude", "skill", "demo"): "missing",
        ("codex", "rules", None): "missing",
    }


def test_write_generates_expected_content(tmp_path):
    root, home = setup(tmp_path)
    r, _ = gen(root, home, "--write")
    assert r.returncode == 0, r.stdout + r.stderr

    claude = (home / ".claude/CLAUDE.md").read_bytes().decode("utf-8")
    codex = (home / ".codex/AGENTS.md").read_bytes().decode("utf-8")
    for text, target in [(claude, "claude"), (codex, "codex")]:
        line1, line2, blank, body = text.split("\n", 3)
        assert line1.startswith("<!-- ") and "请勿手改" in line1
        m = re.fullmatch(r"<!-- brainkit-gen: target=(\w+) sha256=([0-9a-f]{64}) -->", line2)
        assert m and m.group(1) == target
        assert blank == ""
        assert hashlib.sha256(body.encode("utf-8")).hexdigest() == m.group(2)
        assert "\r" not in text and text.endswith("\n") and not text.endswith("\n\n")
    assert "## 甲规则\n\n- 甲的内容\n" in claude and "乙" not in claude
    assert codex.split("\n", 3)[3] == "## 甲规则\n\n- 甲的内容\n\n## 乙规则\n\n- 乙的内容\n"

    skill = home / ".claude/skills/demo"
    assert (skill / "SKILL.md").read_bytes() == (root / "brain/skills/demo/SKILL.md").read_bytes()
    marker = json.loads((skill / ".brainkit-gen.json").read_text(encoding="utf-8"))
    assert marker["source"] == "brain/skills/demo" and re.fullmatch(r"[0-9a-f]{64}", marker["sha256"])

    r, data = gen(root, home, "--check")
    assert r.returncode == 0 and set(status(data).values()) == {"ok"}


def test_hand_edit_is_drift_and_refused(tmp_path):
    root, home = setup(tmp_path)
    gen(root, home, "--write")
    agents = home / ".codex/AGENTS.md"
    agents.write_bytes(agents.read_bytes() + "手改的一行\n".encode())

    r, data = gen(root, home, "--check")
    assert r.returncode == 1 and status(data)[("codex", "rules", None)] == "drift"

    r, data = gen(root, home, "--write")
    assert r.returncode == 1 and status(data)[("codex", "rules", None)] == "refused"
    assert "手改的一行" in agents.read_text(encoding="utf-8")

    r, _ = gen(root, home, "--write", "--force")
    assert r.returncode == 0
    assert "手改的一行" not in agents.read_text(encoding="utf-8")
    backups = [p for p in (root / ".brain/backups").rglob("*") if p.is_file()]
    assert any("手改的一行" in p.read_text(encoding="utf-8") for p in backups)


def test_source_change_makes_targets_stale(tmp_path):
    root, home = setup(tmp_path)
    gen(root, home, "--write")
    write(root, "brain/rules/global/10-alpha.md", "---\ntitle: 甲规则\n---\n- 甲的新内容\n")
    r, data = gen(root, home, "--check")
    assert r.returncode == 1
    assert status(data)[("claude", "rules", None)] == "stale"
    assert status(data)[("codex", "rules", None)] == "stale"
    assert gen(root, home, "--write")[0].returncode == 0
    assert "甲的新内容" in (home / ".claude/CLAUDE.md").read_text(encoding="utf-8")


def test_unmanaged_file_needs_adopt(tmp_path):
    root, home = setup(tmp_path)
    write(home, ".codex/AGENTS.md", "我自己的规则\n")
    r, data = gen(root, home, "--check")
    assert status(data)[("codex", "rules", None)] == "unmanaged"

    r, data = gen(root, home, "--write")
    assert r.returncode == 1 and status(data)[("codex", "rules", None)] == "refused"
    assert (home / ".codex/AGENTS.md").read_text(encoding="utf-8") == "我自己的规则\n"
    assert (home / ".claude/CLAUDE.md").exists()  # 其他目标照常写入

    r, _ = gen(root, home, "--write", "--adopt")
    assert r.returncode == 0
    assert "我自己的规则" not in (home / ".codex/AGENTS.md").read_text(encoding="utf-8")
    backups = [p for p in (root / ".brain/backups").rglob("*") if p.is_file()]
    assert any(p.read_text(encoding="utf-8") == "我自己的规则\n" for p in backups)


def test_unmanaged_skill_dir(tmp_path):
    root, home = setup(tmp_path)
    write(home, ".claude/skills/demo/SKILL.md", "---\nname: demo\ndescription: 别人的\n---\n")
    _, data = gen(root, home, "--check")
    assert status(data)[("claude", "skill", "demo")] == "unmanaged"
    gen(root, home, "--write")
    assert "别人的" in (home / ".claude/skills/demo/SKILL.md").read_text(encoding="utf-8")


def test_orphan_skill_is_reported_not_deleted(tmp_path):
    root, home = setup(tmp_path)
    gen(root, home, "--write")
    (root / "brain/skills/demo/SKILL.md").unlink()
    (root / "brain/skills/demo").rmdir()
    r, data = gen(root, home, "--check")
    assert r.returncode == 0
    assert status(data)[("claude", "skill", "demo")] == "orphan"
    assert (home / ".claude/skills/demo/SKILL.md").exists()


def test_fragment_rule(tmp_path):
    """GEN-001：片段文件名、title、targets。"""
    root, _ = setup(tmp_path)
    assert run_rule(root, "GEN-001") == []
    write(root, "brain/rules/global/bad-name.md", "---\ntitle: 坏名字\n---\n正文\n")
    write(root, "brain/rules/global/30-no-title.md", "---\ntargets: [codex]\n---\n正文\n")
    write(root, "brain/rules/global/40-ghost.md", "---\ntitle: 幽灵\ntargets: [nobody]\n---\n正文\n")
    hits = run_rule(root, "GEN-001")
    assert {v.path for v in hits} == {
        "brain/rules/global/bad-name.md",
        "brain/rules/global/30-no-title.md",
        "brain/rules/global/40-ghost.md",
    }
