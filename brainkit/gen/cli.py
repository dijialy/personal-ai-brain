"""生成、检查与备份客户端文件；不会跟随链接写入。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from brainkit.api import Context, Rule
from brainkit.checks.gen_sources import check_fragments
from brainkit.frontmatter import parse_document

HEADER = "<!-- 由 E:\\Brain 生成，请勿手改。改 brain/rules/global/ 后运行 python -m brainkit gen --write -->"
MARKER = ".brainkit-gen.json"


def linked(path: Path) -> bool:
    """同时识别符号链接和 Windows 联接，包括失效链接。"""
    if path.is_symlink():
        return True
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        # 某些 Windows 目录可枚举失效链接，但按名称 lstat/readlink 却报文件不存在。
        if os.name == "nt":
            try:
                with os.scandir(path.parent) as entries:
                    for entry in entries:
                        if os.path.normcase(entry.name) == os.path.normcase(path.name):
                            attrs = entry.stat(follow_symlinks=False).st_file_attributes
                            return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            except (FileNotFoundError, NotADirectoryError):
                pass
        return False


def linked_parent(path: Path) -> bool:
    return any(linked(parent) for parent in path.parents)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_hash(path: Path) -> str:
    result = hashlib.sha256()
    files = []
    for folder, directories, names in os.walk(path, followlinks=False):
        for name in directories + names:
            child = Path(folder) / name
            if linked(child):
                raise ValueError(f"目录内包含链接，拒绝跟随：{child}")
        files.extend(Path(folder) / name for name in names)
    for child in sorted(files, key=lambda p: p.relative_to(path).as_posix()):
        if child.relative_to(path).as_posix() != MARKER:
            result.update(child.relative_to(path).as_posix().encode("utf-8") + b"\0")
            result.update(child.read_bytes())
    return result.hexdigest()


def destination(value: str, home: Path) -> Path:
    if value == "~":
        return home
    if value.startswith(("~/", "~\\")):
        return Path(os.path.abspath(home / value[2:]))
    if value.startswith("~"):
        raise ValueError("目标路径只支持 ~ 或 ~/ 相对家目录路径")
    return Path(os.path.abspath(value))


def render(root: Path, target: str) -> bytes:
    sections = []
    for path in sorted((root / "brain/rules/global").glob("*.md")):
        doc = parse_document(path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n"))
        if "targets" not in doc.data or target in doc.data["targets"]:
            sections.append(f"## {doc.data['title']}\n\n{doc.body.strip()}\n")
    body = "\n".join(sections).rstrip() + "\n"
    return (
        f"{HEADER}\n<!-- brainkit-gen: target={target} sha256={digest(body.encode())} -->\n\n{body}".encode()
    )


def state(path: Path, kind: str, expected: bytes | str, target: str, name: str | None) -> str:
    if linked_parent(path) or linked(path):
        return "unmanaged"
    if not path.exists():
        return "missing"
    if kind == "rules":
        if not path.is_file():
            return "unmanaged"
        raw = path.read_bytes()
        lines = raw.split(b"\n", 3)
        mark = (
            re.fullmatch(rb"<!-- brainkit-gen: target=([^ ]+) sha256=([0-9a-f]{64}) -->", lines[1])
            if len(lines) == 4
            else None
        )
        if mark is None:
            return "unmanaged"
        if digest(lines[3]) != mark[2].decode():
            return "drift"
        return "ok" if raw == expected else "stale"
    marker = path / MARKER
    if not path.is_dir() or not marker.is_file() or linked(marker):
        return "unmanaged"
    try:
        data = json.loads(marker.read_bytes())
        if not isinstance(data, dict) or not re.fullmatch("[0-9a-f]{64}", str(data.get("sha256", ""))):
            return "unmanaged"
        actual = tree_hash(path)
    except (ValueError, OSError):
        return "drift"
    if actual != data["sha256"]:
        return "drift"
    return "ok" if actual == expected and data.get("source") == f"brain/skills/{name}" else "stale"


def _copy_windows_entry(src: Path, dest: Path) -> None:
    """跨卷复制一项。先查重解析标签，只有普通目录可以递归。"""
    info = src.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        target = os.readlink(src)
        if info.st_reparse_tag == stat.IO_REPARSE_TAG_SYMLINK:
            is_directory = bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
            os.symlink(target, dest, target_is_directory=is_directory)
        elif info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
            # mklink /J 可保留失效 Junction。固定命令只展开一次路径变量。
            if any(c in str(dest) + target for c in '"\r\n'):
                raise ValueError(f"联接路径包含不支持的字符：{src}")
            cmd = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
            result = subprocess.run(
                'cmd.exe /d /v:off /c mklink /J "%BRAIN_JUNCTION%" "%BRAIN_LINK_TARGET%"',
                executable=cmd,
                env={**os.environ, "BRAIN_JUNCTION": str(dest), "BRAIN_LINK_TARGET": target},
                capture_output=True,
                check=False,
            )
            if result.returncode or os.readlink(dest) != target:
                raise OSError(f"无法原样备份目录联接：{src}")
        else:
            raise ValueError(f"不支持的重解析点：{src}")
    elif stat.S_ISDIR(info.st_mode):
        dest.mkdir()
        for child in src.iterdir():
            _copy_windows_entry(child, dest / child.name)
        shutil.copystat(src, dest)
    else:
        shutil.copy2(src, dest)


def _move_backup(src: Path, dest: Path) -> None:
    if os.name != "nt":
        shutil.move(str(src), str(dest))
        return
    try:
        src.rename(dest)
        return
    except OSError as exc:
        if exc.winerror != 17:  # ERROR_NOT_SAME_DEVICE
            raise

    # 复制完整后才发布备份；读盘或创建链接失败时原目录仍可用。
    info = src.lstat()
    with TemporaryDirectory(dir=dest.parent) as staging:
        payload = Path(staging) / "payload"
        _copy_windows_entry(src, payload)
        payload.rename(dest)

    current = src.lstat()
    if not os.path.samestat(info, current) or info.st_reparse_tag != current.st_reparse_tag:
        raise OSError(f"备份期间来源发生替换，保留原位置：{src}")
    if info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
        src.rmdir()
    elif stat.S_ISDIR(info.st_mode) and not (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        shutil.rmtree(src)
    else:
        src.unlink()


class Backups:
    def __init__(self, root: Path):
        self.root = root
        self.folder = None

    def move(self, path: Path, target: str, kind: str, name: str | None) -> None:
        if self.folder is None:
            base = self.root / ".brain/backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
            candidate = base
            suffix = 0
            while candidate.exists():
                suffix += 1
                candidate = base.with_name(f"{base.name}-{suffix}")
            if linked_parent(candidate):
                raise ValueError("备份路径包含链接，拒绝写入")
            candidate.mkdir(parents=True)
            self.folder = candidate
        dest = self.folder / target / kind / (name or path.name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not linked(path):
            _move_backup(path, dest)
            return
        info = {"path": str(path), "link_target": os.readlink(path)}
        note = dest.with_name(dest.name + ".link.json")
        with note.open("xb") as stream:
            stream.write(json.dumps(info, ensure_ascii=False).encode())
        try:
            _move_backup(path, dest)
        except (OSError, ValueError):
            if not os.path.lexists(dest):
                note.unlink()
            raise


def generate(args) -> list[dict]:
    root = Path(args.root).absolute()
    home = Path(args.target_root).absolute() if args.target_root else Path.home()
    with (root / "brain.toml").open("rb") as stream:
        targets = tomllib.load(stream)["targets"]
    rule = Rule("GEN-001", "全局片段", "error", "active", None, "", ("brain/rules/global/*.md",))
    violations = check_fragments(Context(root, rule))
    if violations:
        raise ValueError("；".join(f"{v.path}:{v.line}: {v.message}" for v in violations))
    for fragment in (root / "brain/rules/global").glob("*.md"):
        if linked(fragment) or linked_parent(fragment):
            raise ValueError(f"源片段包含链接：{fragment}")
    sources = {}
    skills_root = root / "brain/skills"
    if linked(skills_root) or linked_parent(skills_root):
        raise ValueError("源 skills 路径包含链接")
    for path in sorted(skills_root.glob("*")):
        if linked(path):
            raise ValueError(f"源 skill 包含链接：{path}")
        if path.is_dir():
            sources[path.name] = (path, tree_hash(path))
    jobs = []
    for target, config in sorted(targets.items()):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", target):
            raise ValueError("目标名只能包含字母、数字、下划线和连字符")
        jobs.append((target, "rules", None, destination(config["rules_file"], home), render(root, target)))
        if config.get("skills_dir"):
            folder = destination(config["skills_dir"], home)
            for name, (_, sha) in sources.items():
                jobs.append((target, "skill", name, folder / name, sha))
            if folder.is_dir() and not linked(folder) and not linked_parent(folder):
                for child in sorted(folder.iterdir()):
                    if (
                        child.name not in sources
                        and child.is_dir()
                        and not linked(child)
                        and (child / MARKER).is_file()
                        and not linked(child / MARKER)
                    ):
                        jobs.append((target, "skill", child.name, child, None))
    items = []
    backups = Backups(root)
    for target, kind, name, path, expected in sorted(jobs, key=lambda j: (j[0], j[1], j[2] or "")):
        status = "orphan" if expected is None else state(path, kind, expected, target, name)
        if args.write and status not in ("ok", "orphan"):
            allowed = (
                status in ("missing", "stale")
                or (status == "unmanaged" and args.adopt)
                or (status == "drift" and args.force)
            )
            if not allowed or linked_parent(path):
                status = "refused"
            else:
                if path.exists() or linked(path):
                    backups.move(path, target, kind, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                if kind == "rules":
                    path.write_bytes(expected)
                else:
                    shutil.copytree(sources[name][0], path)
                    (path / MARKER).write_bytes(
                        json.dumps({"source": f"brain/skills/{name}", "sha256": expected}).encode()
                    )
                status = state(path, kind, expected, target, name)
        items.append({"target": target, "kind": kind, "name": name, "path": str(path), "status": status})
    return items


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="检查或生成客户端规则与 skills")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只读检查")
    mode.add_argument("--write", action="store_true", help="备份后写入")
    parser.add_argument("--root", default=".")
    parser.add_argument("--target-root")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--adopt", action="store_true", help="接管已有目标")
    parser.add_argument("--force", action="store_true", help="覆盖漂移目标")
    args = parser.parse_args(argv)
    if args.check and (args.adopt or args.force):
        parser.error("--adopt 和 --force 只能与 --write 同用")
    try:
        items = generate(args)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps({"version": 1, "items": items}, ensure_ascii=False))
    else:
        for item in items:
            print(f"{item['status']} {item['target']} {item['kind']} {item['path']}")
    return int(any(item["status"] not in ("ok", "orphan") for item in items))
