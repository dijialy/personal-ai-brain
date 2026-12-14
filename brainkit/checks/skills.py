"""Skill 文件的通用 front matter 检查。"""

import re
from pathlib import Path

from brainkit.api import Violation


def check_skill_file(ctx):
    found = []
    for path in ctx.files:
        doc = ctx.record(path)
        if doc.data is None:
            found.append(
                Violation(
                    ctx.rule.id,
                    path,
                    doc.error_line,
                    1,
                    doc.error or "Skill 必须有映射形式的 front matter",
                    "frontmatter",
                )
            )
            continue
        name = doc.data.get("name")
        if (
            not isinstance(name, str)
            or len(name) > 64
            or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name)
            or name != Path(path).parent.name
        ):
            found.append(
                Violation(
                    ctx.rule.id,
                    path,
                    doc.line_of("name"),
                    1,
                    "name 必须等于目录名，符合 slug 格式且不超过 64 字符",
                    "name",
                )
            )
        description = doc.data.get("description")
        if not isinstance(description, str) or not description.strip() or len(description) > 1024:
            found.append(
                Violation(
                    ctx.rule.id,
                    path,
                    doc.line_of("description"),
                    1,
                    "description 必须是非空字符串且不超过 1024 字符",
                    "description",
                )
            )
    return sorted(found, key=Violation.sort_key)
