"""记录扫描、类型化读取边界与候选校验入口；文件始终是权威源。"""

import json
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from brainkit.checks.records import record_date, valid_record_list
from brainkit.frontmatter import ParsedDoc, parse_document
from brainkit.mcp.tx import check_target_boundary
from brainkit.mcp.validation import (
    ValidationFinding,
    ValidationRejectedError,
    ValidationReport,
    VerificationFailure,
    VerificationUnavailableError,
    validate,
    validate_candidate,
)

__all__ = [
    "TYPES",
    "DraftRecord",
    "DraftSnapshot",
    "JsonRecord",
    "OutsideRoot",
    "ReadError",
    "ScanIssue",
    "SearchableRecord",
    "ValidationFinding",
    "ValidationRejectedError",
    "ValidationReport",
    "VerificationFailure",
    "VerificationUnavailableError",
    "build_status_transition_bytes",
    "extract_doc_identity",
    "get_draft_record",
    "get_json_record",
    "get_record",
    "list_draft_snapshots",
    "read_record_snapshot",
    "report_issue",
    "resolve_root",
    "safe_path",
    "scan",
    "scan_searchable",
    "target",
    "validate",
    "validate_candidate",
]

TYPES = {
    "memory": ("mem", "memory"),
    "knowledge": ("kno", "knowledge"),
    "experience": ("exp", "experience"),
    "project": ("prj", "projects"),
}


def resolve_root(root=None):
    if root is not None:
        result = Path(root).resolve()
        if not result.is_dir():
            raise ValueError(f"根目录不存在：{result}")
        return result
    for candidate in (Path.cwd(), *Path.cwd().parents):
        if (candidate / "brain.toml").is_file():
            return candidate
    raise ValueError("找不到 brain.toml，请用 --root 指定仓库根目录")


class ReadError(ValueError):
    """读取域或指定目标不可用；可直接向客户端报告。"""


class OutsideRoot(ValueError):
    pass


@dataclass(frozen=True)
class ScanIssue:
    path: str
    kind: str
    line: int | None = None


@dataclass(frozen=True)
class SearchableRecord:
    id: str
    type: str
    title: str
    status: str
    updated: str | None
    projects: tuple[str, ...]
    tags: tuple[str, ...]
    path: str
    body: str
    confidence: str | None = None
    applies_when: str | None = None
    root: str | None = None


@dataclass(frozen=True)
class JsonRecord:
    id: str
    path: str
    frontmatter: dict[str, Any]
    body: str


@dataclass(frozen=True)
class DraftRecord:
    path: str
    status: str | None
    status_line: int
    updated_line: int


@dataclass(frozen=True)
class DraftSnapshot:
    id: str
    path: str
    status: str | None
    status_line: int | None
    updated_line: int | None
    has_bom: bool
    title: str = ""
    type: str = ""
    updated: str | None = None
    sources: tuple[str, ...] = ()
    body: str = ""


def _valid_list(data: dict[str, Any], field: str) -> tuple[str, ...]:
    value = data.get(field)
    return tuple(value) if valid_record_list(field, value) else ()


def report_issue(path, kind, line=None):
    # 只记录可定位的相对路径，转义换行及控制字符。
    where = json.dumps(path, ensure_ascii=True)
    print(f"brain scan: {kind} {where}" + (f" line={line}" if line else ""), file=sys.stderr)
    return ScanIssue(path, kind, line)


def safe_path(root, relative):
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise OutsideRoot(f"记录路径超出仓库：{relative}")
    return path


def _scan_path(root, relative):
    try:
        return safe_path(root, relative)
    except RuntimeError as exc:
        # Python 3.11 pathlib 将符号链接循环表示为 RuntimeError。
        if str(exc).startswith("Symlink loop from "):
            raise OutsideRoot("无法确认链接边界") from exc
        raise


def _read_entry_with_bytes(root, relative):
    try:
        path = _scan_path(root, relative)
        mode = path.stat().st_mode
        if stat.S_ISDIR(mode):
            return None
        if not stat.S_ISREG(mode):
            return report_issue(relative, "inaccessible")
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
    except OutsideRoot:
        return report_issue(relative, "unsafe_path")
    except OSError:
        return report_issue(relative, "inaccessible")
    except UnicodeDecodeError:
        return report_issue(relative, "invalid")

    doc = parse_document(text.replace("\r\n", "\n").replace("\r", "\n"))
    if doc.data is None or doc.error:
        return report_issue(relative, "invalid", doc.error_line)
    if not isinstance(doc.data.get("id"), str):
        return report_issue(relative, "invalid", doc.line_of("id"))
    return relative, raw, doc


def _scan_with_bytes(root):
    try:
        if not stat.S_ISDIR(root.stat().st_mode):
            raise ReadError("记录根目录不可用")
        brain = _scan_path(root, "brain")
        try:
            brain.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(brain.stat().st_mode):
            raise ReadError("记录读取域不可用")
    except (OSError, OutsideRoot) as exc:
        report_issue("brain", "unsafe_path" if isinstance(exc, OutsideRoot) else "directory")
        raise ReadError("记录读取域不可用") from exc

    listed = failed = 0
    for _, directory in sorted(TYPES.values(), key=lambda item: item[1]):
        relative = f"brain/{directory}"
        try:
            path = _scan_path(root, relative)
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            entries = sorted(path.iterdir(), key=lambda p: p.name)
        except (OSError, OutsideRoot) as exc:
            failed += 1
            yield report_issue(relative, "unsafe_path" if isinstance(exc, OutsideRoot) else "directory")
            continue
        listed += 1
        for entry in entries:
            if entry.name.endswith(".md"):
                result = _read_entry_with_bytes(root, f"{relative}/{entry.name}")
                if result is not None:
                    yield result
    if failed and not listed:
        raise ReadError("记录目录均无法枚举，读取域不可用")


def scan(root):
    for item in _scan_with_bytes(root):
        if isinstance(item, ScanIssue):
            yield item
        else:
            relative, _, doc = item
            yield relative, doc


def _find_record_with_bytes(root, id, *, allow_partial=False):
    prefix, _, slug = id.partition(".")
    expected = None
    for kind, (known_prefix, _) in TYPES.items():
        if prefix == known_prefix:
            try:
                _, expected = target(kind, slug)
            except ValueError:
                pass  # 非规范 id 仍按可解析的真实 id 查找。
            break

    matches = []
    incomplete = False
    target_issue = None
    for item in _scan_with_bytes(root):
        if isinstance(item, ScanIssue):
            incomplete = True
            if expected and Path(item.path) in (Path(expected), Path(expected).parent):
                target_issue = item
        elif item[2].data.get("id") == id:
            matches.append(item)
    if len(matches) > 1:
        raise ReadError("记录 id 不唯一")
    if target_issue:
        reason = {
            "invalid": "目标记录损坏",
            "inaccessible": "目标记录不可访问",
            "unsafe_path": "目标路径安全检查失败",
            "directory": "目标目录无法枚举，无法确认记录",
        }
        raise ReadError(reason[target_issue.kind])
    if matches and (allow_partial or not incomplete):
        return matches[0]
    if incomplete:
        raise ReadError("查找不完整，无法确认记录是否存在")
    raise ReadError("记录不存在")


def get_record(root, id, *, allow_partial=False):
    """MCP 读取可接受无关故障；既有写调用须取得完整读取视图。"""
    relative, _, doc = _find_record_with_bytes(root, id, allow_partial=allow_partial)
    return relative, doc


def _optional_utf8_str(data: dict[str, Any], field: str) -> str | None:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def scan_searchable(root):
    """扫描并投影为强类型只读记录；字段类型或编码非法时隔离为 ScanIssue。"""
    for item in scan(root):
        if isinstance(item, ScanIssue):
            yield item
            continue
        path, doc = item
        data = doc.data
        key = next((k for k in ("type", "status", "title") if not isinstance(data.get(k), str)), None)
        if key:
            yield report_issue(path, "invalid", doc.line_of(key))
            continue
        tags = _valid_list(data, "tags")
        # YAML 转义可产生孤立代理码点。投影检查在过滤之前，诊断与查询无关。
        try:
            for value in (data["id"], data["title"], data["type"], data["status"], *tags):
                value.encode("utf-8")
        except UnicodeEncodeError:
            yield report_issue(path, "invalid")
            continue
        updated = record_date(data.get("updated"))
        yield SearchableRecord(
            id=data["id"],
            type=data["type"],
            title=data["title"],
            status=data["status"],
            updated=updated.isoformat() if updated else None,
            projects=_valid_list(data, "projects"),
            tags=tags,
            path=path,
            body=doc.body,
            confidence=_optional_utf8_str(data, "confidence"),
            applies_when=_optional_utf8_str(data, "applies_when"),
            root=_optional_utf8_str(data, "root"),
        )


def get_json_record(root, id, *, allow_partial=True):
    """读取唯一记录并校验其 frontmatter 可安全编码为 UTF-8 协议 JSON。"""
    path, doc = get_record(root, id, allow_partial=allow_partial)
    try:
        json.dumps(doc.data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        report_issue(path, "invalid")
        raise ReadError("目标记录不能表示为 JSON") from exc
    return JsonRecord(id=id, path=path, frontmatter=doc.data, body=doc.body)


def get_draft_record(root, id):
    """为人工升级读取完整记录视图，返回状态及字段行号。"""
    path, doc = get_record(root, id, allow_partial=False)
    status = doc.data.get("status")
    return DraftRecord(
        path=path,
        status=status if isinstance(status, str) else None,
        status_line=doc.line_of("status"),
        updated_line=doc.line_of("updated"),
    )


def _format_sources(raw_source: Any) -> tuple[str, ...]:
    if not isinstance(raw_source, list):
        return ()
    items: list[str] = []
    for entry in raw_source:
        if isinstance(entry, dict):
            kind = entry.get("kind")
            ref = entry.get("ref")
            kind_str = kind.strip() if isinstance(kind, str) else ""
            ref_str = ref.strip() if isinstance(ref, str) else ""
            if kind_str and ref_str:
                items.append(f"{kind_str}: {ref_str}")
            elif ref_str:
                items.append(ref_str)
            elif kind_str:
                items.append(kind_str)
        elif isinstance(entry, str) and entry.strip():
            items.append(entry.strip())
    return tuple(items)


def _verify_regular_target(root: Path, relative: str) -> None:
    _, target_path = check_target_boundary(root, relative, create_parents=False)
    try:
        st = target_path.lstat()
    except OSError as exc:
        raise ReadError("目标记录不可访问") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ReadError("目标路径不是普通文件")


def _build_draft_snapshot(
    record_id: str, relative: str, raw_bytes: bytes, doc: ParsedDoc
) -> DraftSnapshot:
    data = doc.data or {}
    status = data.get("status")
    title = data.get("title")
    record_type = data.get("type")
    parsed_updated = record_date(data.get("updated"))
    return DraftSnapshot(
        id=record_id,
        path=relative,
        status=status if isinstance(status, str) else None,
        status_line=doc.key_lines.get("status"),
        updated_line=doc.key_lines.get("updated"),
        has_bom=raw_bytes.startswith(b"\xef\xbb\xbf"),
        title=title if isinstance(title, str) else "",
        type=record_type if isinstance(record_type, str) else "",
        updated=parsed_updated.isoformat() if parsed_updated else None,
        sources=_format_sources(data.get("source")),
        body=doc.body,
    )


def read_record_snapshot(root: Path, id: str) -> tuple[str, bytes, DraftSnapshot]:
    """锁外单次读盘同源辅助：返回 (relative, raw_bytes, DraftSnapshot)，并校验目标非链接普通文件。"""
    relative, raw_bytes, doc = _find_record_with_bytes(root, id, allow_partial=False)
    _verify_regular_target(root, relative)
    return relative, raw_bytes, _build_draft_snapshot(id, relative, raw_bytes, doc)


def list_draft_snapshots(root: Path) -> list[tuple[str, bytes, DraftSnapshot]]:
    """扫描全部记录目录并返回所有 draft 快照；任一扫描故障均以 ReadError 失败封闭。"""
    root_path = Path(root)
    drafts: list[tuple[str, bytes, DraftSnapshot]] = []
    for item in _scan_with_bytes(root_path):
        if isinstance(item, ScanIssue):
            raise ReadError(f"扫描记录不完整（{item.path}: {item.kind}），无法确认草稿列表")
        relative, raw_bytes, doc = item
        if doc.data is None or doc.data.get("status") != "draft":
            continue
        _verify_regular_target(root_path, relative)
        record_id = doc.data["id"]
        drafts.append((relative, raw_bytes, _build_draft_snapshot(record_id, relative, raw_bytes, doc)))
    drafts.sort(key=lambda entry: (entry[2].updated or "", entry[2].id, entry[0]))
    return drafts


def _line_eol(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\r"):
        return "\r"
    return "\n"


def _reason_span_end(lines: list[str], start_line: int, closing_idx: int) -> int:
    end_idx = start_line
    while end_idx < closing_idx:
        nxt = lines[end_idx]
        if nxt.startswith((" ", "\t")):
            end_idx += 1
            continue
        if nxt.strip() == "":
            lookahead = end_idx + 1
            while lookahead < closing_idx and lines[lookahead].strip() == "":
                lookahead += 1
            if lookahead < closing_idx and lines[lookahead].startswith((" ", "\t")):
                end_idx = lookahead + 1
                continue
        break
    return end_idx


def build_status_transition_bytes(
    locked_bytes: bytes,
    *,
    new_status: str,
    updated_iso: str,
    deprecated_reason: str | None = None,
) -> bytes:
    """安全原地更新 status、updated 与可选 deprecated_reason；原文件不合法时原样返回交由校验阻断。"""
    if locked_bytes.startswith(b"\xef\xbb\xbf"):
        return locked_bytes
    try:
        text = locked_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return locked_bytes
    doc = parse_document(text.replace("\r\n", "\n").replace("\r", "\n"))
    if doc.error is not None or doc.data is None:
        return locked_bytes
    status_line = doc.key_lines.get("status")
    updated_line = doc.key_lines.get("updated")
    if (
        status_line is None
        or status_line <= 1
        or updated_line is None
        or updated_line <= 1
        or status_line == updated_line
    ):
        return locked_bytes
    lines = text.splitlines(keepends=True)
    closing_idx = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if closing_idx is None or status_line > closing_idx or updated_line > closing_idx:
        return locked_bytes

    status_eol = _line_eol(lines[status_line - 1])
    lines[status_line - 1] = f"status: {new_status}{status_eol}"
    lines[updated_line - 1] = f"updated: {updated_iso}{_line_eol(lines[updated_line - 1])}"

    if deprecated_reason is not None:
        cleaned_reason = " ".join(deprecated_reason.splitlines()).strip()
        rendered_reason = yaml.safe_dump(
            {"deprecated_reason": cleaned_reason},
            allow_unicode=True,
            sort_keys=False,
            width=max(1000, len(cleaned_reason) * 6),
        ).strip()
        if "\n" in rendered_reason or "\r" in rendered_reason:
            return locked_bytes
        reason_line = doc.key_lines.get("deprecated_reason")
        if reason_line is not None:
            if reason_line <= 1 or reason_line > closing_idx or reason_line in (status_line, updated_line):
                return locked_bytes
            end_idx = _reason_span_end(lines, reason_line, closing_idx)
            lines[reason_line - 1 : end_idx] = [f"{rendered_reason}{status_eol}"]
        else:
            lines.insert(closing_idx, f"{rendered_reason}{status_eol}")

    return "".join(lines).encode("utf-8")


def extract_doc_identity(doc: ParsedDoc) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    """从已解析文档提取有效 id 与跨记录引用集合，供 validation.py 使用而不暴露原始 .data。"""
    if doc.error is not None or doc.data is None:
        return None, ()
    raw_id = doc.data.get("id")
    doc_id = raw_id if isinstance(raw_id, str) and raw_id.strip() else None
    refs: list[tuple[str, str]] = []
    for field in ("projects", "supersedes"):
        value = doc.data.get(field)
        if isinstance(value, list):
            refs.extend((field, item) for item in value if isinstance(item, str) and item.strip())
    superseded_by = doc.data.get("superseded_by")
    if isinstance(superseded_by, str) and superseded_by.strip():
        refs.append(("superseded_by", superseded_by))
    source = doc.data.get("source")
    if isinstance(source, list):
        refs.extend(
            ("source", item["ref"])
            for item in source
            if isinstance(item, dict)
            and item.get("kind") == "record"
            and isinstance(item.get("ref"), str)
            and item["ref"].strip()
        )
    return doc_id, tuple(sorted(set(refs)))


def target(type, slug):
    if type not in TYPES:
        raise ValueError("REC-003：type 必须是 memory、knowledge、experience 或 project")
    if len(slug) > 64 or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) is None:
        raise ValueError("REC-004：slug 必须是最长 64 字符的小写字母数字及单连字符")
    prefix, directory = TYPES[type]
    return f"{prefix}.{slug}", f"brain/{directory}/{slug}.md"
