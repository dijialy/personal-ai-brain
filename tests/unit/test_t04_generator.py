"""补充目录哈希、接管、链接边界与正反样例验证。"""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from brainkit.gen.cli import MARKER, tree_hash
from tests.acceptance._util import run_rule, write
from tests.acceptance.test_gen import gen, setup, status


def test_skill_hash_and_stale_drift_force(tmp_path):
    root, home = setup(tmp_path)
    write(root, "brain/skills/demo/data/a.bin", b"\x00\xff")
    gen(root, home, "--write")
    skill = home / ".claude/skills/demo"
    expected = hashlib.sha256(
        b"SKILL.md\0" + (skill / "SKILL.md").read_bytes() + b"data/a.bin\0\x00\xff"
    ).hexdigest()
    assert tree_hash(skill) == expected
    write(root, "brain/skills/demo/data/a.bin", b"new")
    assert status(gen(root, home, "--check")[1])[("claude", "skill", "demo")] == "stale"
    assert gen(root, home, "--write")[0].returncode == 0
    write(skill, "extra.txt", "手动文件")
    assert status(gen(root, home, "--check")[1])[("claude", "skill", "demo")] == "drift"
    assert gen(root, home, "--write", "--adopt")[0].returncode == 1
    assert gen(root, home, "--write", "--force")[0].returncode == 0
    assert not (skill / "extra.txt").exists()
    assert any(p.read_bytes() == "手动文件".encode() for p in (root / ".brain/backups").rglob("extra.txt"))


def test_adopt_preserves_entire_unmanaged_directory(tmp_path):
    root, home = setup(tmp_path)
    write(home, ".claude/skills/demo/notes.txt", "原有内容")
    assert gen(root, home, "--write", "--force")[0].returncode == 1
    assert gen(root, home, "--write", "--adopt")[0].returncode == 0
    assert any(p.read_bytes() == "原有内容".encode() for p in (root / ".brain/backups").rglob("notes.txt"))


def test_backup_timestamp_collision(tmp_path, monkeypatch):
    from datetime import datetime

    from brainkit.gen.cli import Backups

    class FixedTime:
        @staticmethod
        def now():
            return datetime(2026, 12, 2, 12, 0, 0)

    monkeypatch.setattr("brainkit.gen.cli.datetime", FixedTime)
    path = write(tmp_path, "original", "一")
    first = Backups(tmp_path)
    first.move(path, "codex", "rules", None)
    write(tmp_path, "original", "二")
    second = Backups(tmp_path)
    second.move(path, "codex", "rules", None)
    assert first.folder != second.folder
    assert (first.folder / "codex/rules/original").read_bytes() == "一".encode()
    assert (second.folder / "codex/rules/original").read_bytes() == "二".encode()


def test_orphan_write_preserves_bytes(tmp_path):
    root, home = setup(tmp_path)
    gen(root, home, "--write")
    # 移动源以模拟删除，不删除已有文件。
    (root / "brain/skills/demo").rename(root / "removed-demo")
    skill = home / ".claude/skills/demo"
    before = {p.relative_to(skill): p.read_bytes() for p in skill.rglob("*") if p.is_file()}
    result, data = gen(root, home, "--write", "--force", "--adopt")
    assert result.returncode == 0
    assert status(data)[("claude", "skill", "demo")] == "orphan"
    assert before == {p.relative_to(skill): p.read_bytes() for p in skill.rglob("*") if p.is_file()}


def junction(link, target):
    # Windows 联接不需要符号链接特权；其他平台直接建立目录链接。
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_linked_skill_adopt_preserves_link_target(tmp_path):
    root, home = setup(tmp_path)
    external = tmp_path / "external"
    write(external, "precious.txt", "链接外部")
    junction(home / ".claude/skills/demo", external)
    assert status(gen(root, home, "--check")[1])[("claude", "skill", "demo")] == "unmanaged"
    assert gen(root, home, "--write", "--adopt")[0].returncode == 0
    assert (external / "precious.txt").read_bytes() == "链接外部".encode()
    assert not (external / MARKER).exists()
    assert (home / ".claude/skills/demo" / MARKER).is_file()
    notes = list((root / ".brain/backups").rglob("*.link.json"))
    assert len(notes) == 1 and "external" in json.loads(notes[0].read_bytes())["link_target"]


def test_linked_parent_refused_even_with_adopt(tmp_path):
    root, home = setup(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    junction(home / ".claude", external)
    result, data = gen(root, home, "--write", "--adopt", "--force")
    assert result.returncode == 1
    assert status(data)[("claude", "rules", None)] == "refused"
    assert list(external.iterdir()) == []


def test_nested_source_junction_rejected_before_traversal(tmp_path):
    root, home = setup(tmp_path)
    junction(root / "brain/skills/demo/loop", root / "brain/skills/demo")
    with pytest.raises(ValueError, match="包含链接"):
        tree_hash(root / "brain/skills/demo")
    assert gen(root, home, "--write")[0].returncode == 2
    assert list(home.iterdir()) == []


@pytest.mark.parametrize("side", ["pass", "fail"])
def test_gen_fixtures(side):
    cases = Path("tests/rules/GEN-001") / side
    assert list(cases.iterdir())
    for case in cases.iterdir():
        assert bool(run_rule(case, "GEN-001")) == (side == "fail")


@pytest.mark.parametrize(
    "fields", ["title: ''", "title: 3", "title: 好\ntargets: codex", "title: 好\ntargets: [3]"]
)
def test_invalid_fragments_refuse_write(tmp_path, fields):
    root, home = setup(tmp_path)
    write(root, "brain/rules/global/10-alpha.md", f"---\n{fields}\n---\n内容\n")
    assert run_rule(root, "GEN-001")
    assert gen(root, home, "--write")[0].returncode == 2
    assert list(home.iterdir()) == []
