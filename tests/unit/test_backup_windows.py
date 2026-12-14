"""Windows 真实跨卷验证；可用 BRAINKIT_TEST_OTHER_VOLUME 指定第二个卷上的临时目录。"""

import hashlib
import json
import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from brainkit.gen.cli import MARKER, Backups
from tests.acceptance._util import write
from tests.acceptance.test_gen import gen, setup
from tests.unit.test_t04_generator import junction

pytestmark = pytest.mark.skipif(os.name != "nt", reason="需要 Windows NTFS 联接")


@pytest.fixture
def two_volumes():
    # 某些 Windows 安装的系统 Temp 会把失效重解析点报告为文件不存在。
    local_base = Path.home()
    other = Path(os.environ.get("BRAINKIT_TEST_OTHER_VOLUME", Path(__file__).resolve().parents[2]))
    if other.stat().st_dev == local_base.stat().st_dev:
        pytest.skip("请将 BRAINKIT_TEST_OTHER_VOLUME 指向另一卷上的可写目录")
    with (
        TemporaryDirectory(prefix="brain-t01-", dir=local_base) as local,
        TemporaryDirectory(prefix="brain-t01-", dir=other) as remote,
    ):
        assert Path(local).stat().st_dev != Path(remote).stat().st_dev
        yield Path(local), Path(remote)


def hashes(folder):
    return {
        p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in folder.rglob("*")
        if p.is_file()
    }


def test_cross_volume_adopt_and_restore_junction(two_volumes):
    local, remote = two_volumes
    root, _ = setup(remote)
    home = local / "home"
    external = local / "external"
    write(external, "keep.bin", b"\x00\xff")
    write(external, "nested/data.txt", "原样保留")
    before = hashes(external)
    assert len(before) == 2
    skill = home / ".claude/skills/demo"
    junction(skill, external)
    original_target = os.readlink(skill)

    result, _ = gen(root, home, "--write", "--adopt")
    assert result.returncode == 0, result.stderr
    (saved,) = (root / ".brain/backups").glob("*/claude/skill/demo")
    assert saved.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    assert os.readlink(saved) == original_target
    assert saved.samefile(external)
    note = json.loads(saved.with_suffix(".link.json").read_bytes())
    assert note == {"path": str(skill), "link_target": original_target}
    assert (skill / MARKER).is_file()
    assert hashes(external) == before

    # 按原有元数据在原位置恢复，检验路径、链接类型和外部文件内容。
    skill.rename(skill.with_name("generated"))
    junction(Path(note["path"]), Path(note["link_target"]))
    assert os.readlink(skill) == original_target
    assert hashes(skill) == before == hashes(external)


def test_cross_volume_directory_with_nested_junction(two_volumes):
    local, remote = two_volumes
    folder = local / "original"
    write(folder, "sub/data.bin", b"\x00regular")
    (folder / "empty").mkdir()
    external = local / "outside"
    write(external, "keep.txt", "保留")
    before = hashes(external)
    junction(folder / "sub/link", external)
    target = os.readlink(folder / "sub/link")

    backup = Backups(remote)
    backup.move(folder, "claude", "skill", "demo")
    saved = backup.folder / "claude/skill/demo"
    assert not folder.exists()
    assert (saved / "sub/data.bin").read_bytes() == b"\x00regular"
    assert list((saved / "empty").iterdir()) == []
    assert (saved / "sub/link").lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    assert os.readlink(saved / "sub/link") == target
    assert hashes(external) == before


@pytest.mark.parametrize("directory", [True, False])
def test_cross_volume_dangling_symlink_keeps_type_and_relative_target(two_volumes, directory):
    local, remote = two_volumes
    link = local / "original"
    try:
        link.symlink_to("relative-missing", target_is_directory=directory)
    except OSError as exc:
        if exc.winerror == 1314:
            pytest.skip("创建符号链接需要开发者模式或相应权限")
        raise
    backup = Backups(remote)
    backup.move(link, "codex", "rules", None)
    saved = backup.folder / "codex/rules/original"
    assert not os.path.lexists(link)
    assert saved.is_symlink()
    assert bool(saved.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY) == directory
    assert os.readlink(saved) == "relative-missing"
    assert json.loads(saved.with_suffix(".link.json").read_bytes())["link_target"] == "relative-missing"


def test_cross_volume_plain_directory(two_volumes):
    local, remote = two_volumes
    original = local / "original"
    write(original, "a/b.bin", b"\x00\x01\xff")
    write(original, "c.txt", "普通文件")
    before = hashes(original)
    backup = Backups(remote)
    backup.move(original, "codex", "skill", "demo")
    assert not original.exists()
    assert hashes(backup.folder / "codex/skill/demo") == before


def test_cross_volume_broken_junction_preserves_literal_target(two_volumes):
    import _winapi

    local, remote = two_volumes
    external = local / "old %PATH% & ! ^ target"
    external.mkdir()
    link = local / "original"
    _winapi.CreateJunction(str(external), str(link))
    target = os.readlink(link)
    external.rename(local / "relocated")
    assert not link.exists()
    backup = Backups(remote)
    backup.move(link, "codex", "skill", "demo")
    saved = backup.folder / "codex/skill/demo"
    assert saved.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    assert os.readlink(saved) == target
    assert not os.path.lexists(link)


def test_copy_failure_preserves_junction_and_external_data(two_volumes, monkeypatch):
    from brainkit.gen import cli

    local, remote = two_volumes
    external = local / "original-data"
    write(external, "key.bin", b"keep")
    before = hashes(external)
    link = local / "original"
    junction(link, external)
    target = os.readlink(link)

    def fail_copy(*args):
        raise PermissionError("backup write denied")

    monkeypatch.setattr(cli, "_copy_windows_entry", fail_copy)
    backup = Backups(remote)
    with pytest.raises(PermissionError, match="backup write denied"):
        backup.move(link, "codex", "skill", "demo")
    assert os.readlink(link) == target
    assert hashes(external) == before
    assert list((backup.folder / "codex/skill").iterdir()) == []


def test_unreadable_dangling_rules_link_refuses_write(tmp_path, monkeypatch):
    # Windows 过滤驱动可能对仍存在的失效链接返回 FILE_NOT_FOUND。
    root, home = setup(tmp_path)
    rules = home / ".claude/CLAUDE.md"
    rules.parent.mkdir()
    missing_target = tmp_path / "external.txt"
    try:
        rules.symlink_to(missing_target)
    except OSError as exc:
        if exc.winerror == 1314:
            pytest.skip("创建符号链接需要开发者模式或相应权限")
        raise
    from argparse import Namespace

    from brainkit.gen.cli import generate

    args = Namespace(root=root, target_root=home, write=True, force=False, adopt=True)
    real_lstat = Path.lstat
    real_readlink = os.readlink

    def lstat(path):
        if path == rules:
            raise FileNotFoundError(str(path))
        return real_lstat(path)

    def readlink(path):
        if path == rules:
            raise FileNotFoundError(str(path))
        return real_readlink(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(os, "readlink", readlink)
    with pytest.raises(FileNotFoundError, match="CLAUDE"):
        generate(args)
    assert not missing_target.exists()


def test_cross_volume_unknown_reparse_tag_refuses_traversal(two_volumes, monkeypatch):
    from types import SimpleNamespace

    local, remote = two_volumes
    external = local / "external"
    write(external, "nested/keep.bin", b"original")
    before = hashes(external)
    source = local / "source"
    junction(source, external)
    identity = source.lstat()
    real_lstat = Path.lstat
    real_iterdir = Path.iterdir

    def unknown_tag(path):
        if path == source:
            return SimpleNamespace(
                st_mode=identity.st_mode,
                st_file_attributes=identity.st_file_attributes,
                st_reparse_tag=0x20001234,
            )
        return real_lstat(path)

    def guard_traversal(path):
        if path == source:
            pytest.fail("未知标签被当作目录遍历")
        return real_iterdir(path)

    backup = Backups(remote)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", unknown_tag)
        patch.setattr(Path, "iterdir", guard_traversal)
        with pytest.raises(ValueError, match="不支持的重解析点"):
            backup.move(source, "codex", "skill", "demo")

    assert os.path.samestat(source.lstat(), identity)
    assert source.samefile(external)
    assert hashes(external) == before
    assert list((backup.folder / "codex/skill").iterdir()) == []


@pytest.mark.parametrize("character", ['"', "\r", "\n"], ids=["quote", "cr", "lf"])
def test_cross_volume_unsafe_junction_target_refused_before_cmd(two_volumes, monkeypatch, character):
    from unittest.mock import Mock

    from brainkit.gen import cli

    local, remote = two_volumes
    external = local / "external"
    write(external, "keep.bin", b"original")
    before = hashes(external)
    source = local / "source"
    junction(source, external)
    target = os.readlink(source)
    real_readlink = os.readlink
    run = Mock(side_effect=AssertionError("路径校验前启动了进程"))

    def unsafe_target(path):
        return target + character if path == source else real_readlink(path)

    backup = Backups(remote)
    with monkeypatch.context() as patch:
        patch.setattr(os, "readlink", unsafe_target)
        patch.setattr(cli.subprocess, "run", run)
        with pytest.raises(ValueError, match="联接路径包含不支持的字符"):
            backup.move(source, "codex", "skill", "demo")

    run.assert_not_called()
    assert os.readlink(source) == target
    assert source.samefile(external)
    assert hashes(external) == before
    assert list((backup.folder / "codex/skill").iterdir()) == []


def test_cross_volume_replaced_source_is_preserved(two_volumes, monkeypatch):
    from brainkit.gen import cli

    local, remote = two_volumes
    source = local / "source"
    replacement = local / "replacement"
    parked = local / "parked"
    write(source, "keep.bin", b"original")
    write(replacement, "keep.bin", b"replacement")
    original_hashes = hashes(source)
    replacement_hashes = hashes(replacement)
    original_id = source.lstat()
    replacement_id = replacement.lstat()
    assert original_id.st_reparse_tag == replacement_id.st_reparse_tag
    assert not os.path.samestat(original_id, replacement_id)
    real_copy = cli._copy_windows_entry

    def copy_then_replace(path, dest):
        real_copy(path, dest)
        if path == source:
            source.rename(parked)
            replacement.rename(source)

    monkeypatch.setattr(cli, "_copy_windows_entry", copy_then_replace)
    backup = Backups(remote)
    with pytest.raises(OSError, match="备份期间来源发生替换"):
        backup.move(source, "codex", "skill", "demo")

    assert os.path.samestat(source.lstat(), replacement_id)
    assert hashes(source) == replacement_hashes
    assert os.path.samestat(parked.lstat(), original_id)
    assert hashes(parked) == original_hashes
    saved = backup.folder / "codex/skill/demo"
    assert list(saved.parent.iterdir()) == [saved]
    assert hashes(saved) == original_hashes
