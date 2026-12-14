"""带行号的 front matter 解析。记录、SKILL.md、全局规则片段共用。

契约文件（Lead 维护）：Worker 不改本文件，需要改动时在报告的 requests 里提出。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml


@dataclass
class ParsedDoc:
    has_frontmatter: bool
    data: dict[str, Any] | None  # front matter 映射；不存在、解析失败或不是映射时为 None
    error: str | None  # 解析失败的中文原因；成功为 None
    error_line: int  # 出错行号（从 1 开始）；成功时为 1
    key_lines: dict[str, int] = field(default_factory=dict)  # 顶层键 -> 所在行号
    body: str = ""  # front matter 之后的正文；没有 front matter 时为全文
    body_line: int = 1  # 正文第一行的行号

    def line_of(self, key: str) -> int:
        """字段所在行；字段不存在时返回 1。"""
        return self.key_lines.get(key, 1)


class _NoTimestampLoader(yaml.SafeLoader):
    """SafeLoader，但不把 `2026-12-01` 这类值隐式转成日期对象。

    日期一律保留为字符串，由 REC-003 校验；否则 `2026-02-30` 这种不存在的日期会让 PyYAML 直接抛
    ValueError，整个文件无法解析（T02 报告的问题）。
    """


_NoTimestampLoader.yaml_implicit_resolvers = {
    first: [(tag, regex) for tag, regex in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _from_yaml_package(exc: BaseException) -> bool:
    tb = exc.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    module_name = tb.tb_frame.f_globals.get("__name__", "")
    return module_name == "yaml" or module_name.startswith("yaml.")


def _yaml_error_doc(exc: BaseException, body: str, body_line: int) -> ParsedDoc:
    mark = getattr(exc, "problem_mark", None)
    line = mark.line + 2 if mark is not None else 2
    raw = getattr(exc, "problem", None) or str(exc)
    problem = raw.splitlines()[0] if raw else type(exc).__name__
    return ParsedDoc(
        True, None, f"front matter 不是合法 YAML：{problem}", line, body=body, body_line=body_line
    )


def parse_document(text: str) -> ParsedDoc:
    """解析 `---` 包围的 YAML front matter。输入应已去掉 BOM、换行统一为 LF（Context.read_text 负责）。"""
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return ParsedDoc(False, None, "缺少 front matter：文件第一行必须是 ---", 1, body=text, body_line=1)

    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return ParsedDoc(True, None, "front matter 没有结束的 --- 行", 1, body="", body_line=len(lines) + 1)

    fm_text = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :])
    body_line = end + 2
    try:
        node = yaml.compose(fm_text, Loader=_NoTimestampLoader)
        data = yaml.load(fm_text, Loader=_NoTimestampLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        return _yaml_error_doc(exc, body, body_line)
    except (KeyError, IndexError, AttributeError) as exc:
        # PyYAML 的显式 !!bool、!!int/float、!!timestamp 可从标量构造器抛出内建异常。
        if not _from_yaml_package(exc):
            raise
        return _yaml_error_doc(exc, body, body_line)

    if not isinstance(data, dict) or not isinstance(node, yaml.MappingNode):
        return ParsedDoc(True, None, "front matter 必须是键值映射", 2, body=body, body_line=body_line)

    key_lines = {str(k.value): k.start_mark.line + 2 for k, _ in node.value}
    return ParsedDoc(True, data, None, 1, key_lines=key_lines, body=body, body_line=body_line)
