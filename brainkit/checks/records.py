"""记录规则 REC-001..010；只通过 Context 读取仓库文件。"""

import re
from collections import defaultdict
from datetime import date
from pathlib import PurePosixPath, PureWindowsPath

from brainkit.api import Context, Violation

TYPES = {
    "memory": ("mem", "memory"),
    "knowledge": ("kno", "knowledge"),
    "experience": ("exp", "experience"),
    "project": ("prj", "projects"),
}
REQUIRED = ("id", "type", "title", "status", "created", "updated", "confidence", "source")
FIELDS = set(REQUIRED) | {
    "projects",
    "tags",
    "supersedes",
    "superseded_by",
    "deprecated_reason",
    "applies_when",
    "root",
}
SOURCE_KINDS = {"human", "conversation", "file", "url", "commit", "record"}
ID_PATTERN = re.compile(r"(mem|kno|exp|prj)\.([a-z0-9]+(?:-[a-z0-9]+)*)")


def _empty(value):
    return value is None or (isinstance(value, str) and not value.strip()) or value == []


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def record_date(value):
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _docs(ctx):
    for path in ctx.files:
        doc = ctx.record(path)
        if doc.data is not None and doc.error is None:
            yield path, doc


def _hit(ctx, path, doc, field, message, key=None):
    return Violation(ctx.rule.id, path, doc.line_of(field), 1, message, key or field)


def _sorted(hits):
    return sorted(hits, key=lambda hit: hit.sort_key())


def check_frontmatter(ctx: Context):
    hits = []
    for path in ctx.files:
        doc = ctx.record(path)
        if doc.error is not None or doc.data is None:
            hits.append(
                Violation(
                    ctx.rule.id,
                    path,
                    doc.error_line,
                    1,
                    f"{doc.error or 'front matter 无法解析'}；请用两行 --- 包围合法的 YAML 键值映射",
                    "frontmatter",
                )
            )
    return _sorted(hits)


def _required_fields(type_):
    if type_ == "experience":
        return (*REQUIRED, "applies_when")
    if type_ == "project":
        return (*REQUIRED, "root")
    return REQUIRED


def check_required_fields(ctx: Context):
    hits = []
    for path, doc in _docs(ctx):
        for field in _required_fields(doc.data.get("type")):
            if _empty(doc.data.get(field)):
                hits.append(
                    _hit(ctx, path, doc, field, f"缺少必填字段 {field}：请在 front matter 中填写非空值")
                )
    return _sorted(hits)


def valid_record_list(field, value):
    return isinstance(value, list) and all(
        _text(item) and (field != "projects" or item.startswith("prj.")) for item in value
    )


def _valid_field(field, value):
    if field in {"created", "updated"}:
        return record_date(value) is not None
    if field in {"type", "status", "confidence"}:
        choices = {
            "type": TYPES,
            "status": ("draft", "active", "deprecated"),
            "confidence": ("verified", "unverified"),
        }
        return isinstance(value, str) and value in choices[field]
    if field == "source":
        return isinstance(value, list) and all(
            isinstance(item, dict)
            and set(item) == {"kind", "ref"}
            and isinstance(item["kind"], str)
            and item["kind"] in SOURCE_KINDS
            and _text(item["ref"])
            for item in value
        )
    if field in {"projects", "tags", "supersedes"}:
        return valid_record_list(field, value)
    if field == "deprecated_reason":
        return isinstance(value, str)
    if field == "root":
        return _text(value) and (PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute())
    if field == "title":
        return _text(value) and len(value) <= 120
    return _text(value)


def check_field_values(ctx: Context):
    hits = []
    for path, doc in _docs(ctx):
        required = _required_fields(doc.data.get("type"))
        for field, value in doc.data.items():
            if (
                isinstance(field, str)
                and field in FIELDS
                and not (field in required and _empty(value))
                and not _valid_field(field, value)
            ):
                hits.append(_hit(ctx, path, doc, field, f"字段 {field} 的类型或取值不合法：请按记录规格填写"))
    return _sorted(hits)


def check_id(ctx: Context):
    hits = []
    for path, doc in _docs(ctx):
        value, type_ = doc.data.get("id"), doc.data.get("type")
        if not _text(value) or not isinstance(type_, str) or type_ not in TYPES:
            continue
        match = ID_PATTERN.fullmatch(value)
        prefix, directory = TYPES[type_]
        if (
            not match
            or len(match[2]) > 64
            or match[1] != prefix
            or path != f"brain/{directory}/{match[2]}.md"
        ):
            hits.append(
                _hit(
                    ctx, path, doc, "id", "id 格式或位置不一致：请使用类型对应前缀、合法 slug 和同名目录文件"
                )
            )
    return _sorted(hits)


def _all_ids(ctx):
    ids = defaultdict(list)
    for path in ctx.glob("brain/**/*.md"):
        doc = ctx.record(path)
        if doc.error is None and doc.data is not None and _text(doc.data.get("id")):
            ids[doc.data["id"]].append(path)
    return ids


def check_unique_ids(ctx: Context):
    ids = _all_ids(ctx)
    hits = []
    for path, doc in _docs(ctx):
        value = doc.data.get("id")
        if _text(value) and len(ids[value]) > 1:
            hits.append(_hit(ctx, path, doc, "id", f"id {value} 重复：请为每条记录设置唯一 id", value))
    return _sorted(hits)


def check_dates(ctx: Context):
    hits = []
    for path, doc in _docs(ctx):
        created, updated = record_date(doc.data.get("created")), record_date(doc.data.get("updated"))
        if created is not None and updated is not None and updated < created:
            hits.append(
                _hit(
                    ctx, path, doc, "updated", "updated 早于 created：请将更新日期改为不早于创建日期", "dates"
                )
            )
    return _sorted(hits)


def check_deprecation(ctx: Context):
    hits = []
    for path, doc in _docs(ctx):
        data = doc.data
        if data.get("status") == "deprecated":
            if not _text(data.get("superseded_by")) and not _text(data.get("deprecated_reason")):
                hits.append(
                    _hit(
                        ctx,
                        path,
                        doc,
                        "status",
                        "废弃记录缺少说明：请填写 superseded_by 或 deprecated_reason",
                        "deprecation",
                    )
                )
        elif "superseded_by" in data:
            hits.append(
                _hit(
                    ctx,
                    path,
                    doc,
                    "superseded_by",
                    "非废弃记录含 superseded_by：请移除此字段或改为 deprecated",
                    "deprecation",
                )
            )
    return _sorted(hits)


def check_references(ctx: Context):
    ids = _all_ids(ctx)
    hits = []
    for path, doc in _docs(ctx):
        refs = []
        for field in ("projects", "supersedes"):
            value = doc.data.get(field)
            if isinstance(value, list):
                refs.extend((field, item) for item in value if _text(item))
        if _text(doc.data.get("superseded_by")):
            refs.append(("superseded_by", doc.data["superseded_by"]))
        source = doc.data.get("source")
        if isinstance(source, list):
            refs.extend(
                ("source", item["ref"])
                for item in source
                if isinstance(item, dict) and item.get("kind") == "record" and _text(item.get("ref"))
            )
        for field, target in sorted(set(refs)):
            if target not in ids:
                hits.append(
                    _hit(
                        ctx,
                        path,
                        doc,
                        field,
                        f"字段 {field} 引用的 {target} 不存在：请修正 id 或补充目标记录",
                        f"{field}:{target}",
                    )
                )
    return _sorted(hits)


def check_unknown_fields(ctx: Context):
    hits = []
    for path, doc in _docs(ctx):
        for field in doc.data:
            if not isinstance(field, str) or (field not in FIELDS and not field.startswith("x-")):
                hits.append(
                    _hit(
                        ctx,
                        path,
                        doc,
                        str(field),
                        f"未知字段 {field}：请使用规格字段，自定义字段须以 x- 开头",
                    )
                )
    return _sorted(hits)


def check_body(ctx: Context):
    return _sorted(
        [
            _hit(ctx, path, doc, "body", "记录正文为空：请在 front matter 后补充正文")
            for path, doc in _docs(ctx)
            if not doc.body.strip()
        ]
    )
