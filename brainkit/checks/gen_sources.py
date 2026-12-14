"""GEN-001：验证全局规则片段，不访问客户端目录。"""

import re
import tomllib
from pathlib import Path

from brainkit.api import Context, Violation


def check_fragments(ctx: Context) -> list[Violation]:
    with (ctx.root / "brain.toml").open("rb") as stream:
        targets = tomllib.load(stream).get("targets", {})
    hits = []
    for path in ctx.files:
        doc = ctx.record(path)
        errors = []
        if not re.fullmatch(r"[0-9]{2}-[a-z0-9]+(?:-[a-z0-9]+)*\.md", Path(path).name):
            errors.append((1, "filename", "文件名应为两位数字加小写 slug，例如 10-example.md"))
        if doc.error:
            errors.append((doc.error_line, "frontmatter", doc.error))
        else:
            title = doc.data.get("title")
            if not isinstance(title, str) or not title.strip():
                errors.append((doc.line_of("title"), "title", "title 必须是非空字符串"))
            selected = doc.data.get("targets", list(targets))
            if not isinstance(selected, list) or any(
                not isinstance(t, str) or t not in targets for t in selected
            ):
                errors.append((doc.line_of("targets"), "targets", "targets 必须是已配置目标名的列表"))
        for line, key, message in errors:
            hits.append(Violation("GEN-001", path, line, 1, message, key))
    return sorted(hits, key=lambda v: v.sort_key())
