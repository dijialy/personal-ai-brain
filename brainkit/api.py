"""检查函数共用的契约，见 docs/spec/02-rules-and-lint.md。

契约文件（Lead 维护）：运行器和所有检查模块只依赖这里和 frontmatter.py。
Worker 不改本文件，需要改动时在报告的 requests 里提出。
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from brainkit.frontmatter import ParsedDoc, parse_document

SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"}


@dataclass(frozen=True)
class Violation:
    rule: str  # 规则编号
    path: str  # 相对根的 POSIX 路径
    line: int  # 从 1 开始；未知时 1
    col: int  # 从 1 开始；未知时 1
    message: str  # 中文：错在哪、怎么改
    key: str  # 基线指纹键：稳定、不含行号（见 docs/spec/03-baseline.md）

    def sort_key(self) -> tuple:
        return (self.path, self.line, self.col, self.rule, self.key)


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    severity: str  # error | warn
    status: str  # active | proposed | retired
    skill: str | None
    check: str  # "包.模块:函数"
    paths: tuple[str, ...]
    fixtures: str = "required"  # required | acceptance
    acceptance_test: str | None = None
    report: str = "changed"  # changed | always

    @classmethod
    def from_dict(cls, d: dict) -> Rule:
        """宽松构造：不做合法性校验（那是 REG-001 的事），缺字段用默认值。"""
        return cls(
            id=str(d.get("id", "")),
            title=str(d.get("title", "")),
            severity=str(d.get("severity", "error")),
            status=str(d.get("status", "active")),
            skill=d.get("skill"),
            check=str(d.get("check", "")),
            paths=tuple(str(p) for p in (d.get("paths") or [])),
            fixtures=str(d.get("fixtures", "required")),
            acceptance_test=d.get("acceptance_test"),
            report=str(d.get("report", "changed")),
        )


CheckFn = Callable[["Context"], Iterable[Violation]]


@lru_cache(maxsize=256)
def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """从根锚定的 glob：`*` `?` 不跨 `/`；`**/` 匹配零层或多层目录；结尾的 `**` 匹配其下全部内容。"""
    i, out = 0, []
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def walk_files(root: Path) -> list[str]:
    """root 下全部文件的相对 POSIX 路径（排序），跳过 SKIP_DIRS。"""
    result = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for name in filenames:
            result.append(name if rel_dir == "." else f"{rel_dir}/{name}")
    return sorted(result)


def match_paths(root: Path, patterns: Iterable[str]) -> list[str]:
    regexes = [glob_to_regex(p) for p in patterns]
    return [f for f in walk_files(Path(root)) if any(r.match(f) for r in regexes)]


class Context:
    """一次检查调用的上下文。运行器为每条规则构造一个；测试可以直接构造。"""

    def __init__(
        self,
        root: Path | str,
        rule: Rule,
        files: Iterable[str] | None = None,
        base: str | None = None,
        git_show: Callable[[str, str], str | None] | None = None,
    ) -> None:
        self.root = Path(root)
        self.rule = rule
        self.files = sorted(files) if files is not None else match_paths(self.root, rule.paths)
        self.base = base  # 仅 --changed --base 时有值
        self._git_show = git_show  # 运行器注入：(ref, path) -> 内容或 None（该版本没有此文件）
        self._docs: dict[str, ParsedDoc] = {}

    def glob(self, pattern: str) -> list[str]:
        return match_paths(self.root, [pattern])

    def read_bytes(self, path: str) -> bytes:
        return (self.root / path).read_bytes()

    def read_text(self, path: str) -> str:
        """UTF-8 解码（非法字节替换）、去掉 BOM、CRLF/CR 统一为 LF。编码问题由 FMT-001 单独报告。"""
        text = self.read_bytes(path).decode("utf-8", errors="replace")
        text = text.removeprefix("﻿")
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def record(self, path: str) -> ParsedDoc:
        """带缓存的 front matter 解析，适用于记录、SKILL.md、规则片段。"""
        if path not in self._docs:
            self._docs[path] = parse_document(self.read_text(path))
        return self._docs[path]

    def read_text_at(self, ref: str, path: str) -> str | None:
        """读取某个 git 版本里的文件；只在运行器注入了 git_show 时可用（--changed 模式）。"""
        if self._git_show is None:
            raise RuntimeError("read_text_at 只在 --changed 模式下可用")
        return self._git_show(ref, path)
