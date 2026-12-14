"""T03-B 候选写入验证引擎：安全快照、窄 Context 适配、F1-F10 Fail Closed 与跨记录增量差分。"""

from __future__ import annotations

import importlib
import os
import re
import stat
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from brainkit.api import SKIP_DIRS, CheckFn, Context, Rule, Violation, glob_to_regex
from brainkit.frontmatter import ParsedDoc, parse_document
from brainkit.mcp.tx import is_reparse_or_symlink, is_valid_relative_posix
from brainkit.registry import Registry, load_registry

# 显式规则分类表（11 条已知 active REC/FMT 规则）：(预期 check 路径, 范围类型)
RULE_CLASSIFICATION: dict[str, tuple[str, str]] = {
    "FMT-001": ("brainkit.checks.fmt:check_encoding", "local"),
    "REC-001": ("brainkit.checks.records:check_frontmatter", "local"),
    "REC-002": ("brainkit.checks.records:check_required_fields", "local"),
    "REC-003": ("brainkit.checks.records:check_field_values", "local"),
    "REC-004": ("brainkit.checks.records:check_id", "local"),
    "REC-005": ("brainkit.checks.records:check_unique_ids", "cross_id"),
    "REC-006": ("brainkit.checks.records:check_dates", "local"),
    "REC-007": ("brainkit.checks.records:check_deprecation", "local"),
    "REC-008": ("brainkit.checks.records:check_references", "cross_ref"),
    "REC-009": ("brainkit.checks.records:check_unknown_fields", "local"),
    "REC-010": ("brainkit.checks.records:check_body", "local"),
}

_VALID_SEVERITIES = ("error", "warn")
_VALID_STATUSES = ("active", "proposed", "retired")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class ValidationFinding:
    rule: str
    path: str
    line: int
    col: int
    message: str
    key: str
    severity: str
    scope: str  # "candidate" | "cross_new" | "cross_preexisting" | "cross_resolved"

    def sort_key(self) -> tuple[str, int, int, str, str]:
        return (self.path, self.line, self.col, self.rule, self.key)


@dataclass(frozen=True)
class VerificationFailure:
    code: str
    message: str
    rule: str | None = None
    path: str | None = None


@dataclass(frozen=True)
class ValidationReport:
    ok: bool
    candidate_path: str
    candidate_errors: tuple[ValidationFinding, ...] = ()
    new_cross_errors: tuple[ValidationFinding, ...] = ()
    warnings: tuple[ValidationFinding, ...] = ()
    preexisting_diagnostics: tuple[ValidationFinding, ...] = ()
    resolved_diagnostics: tuple[ValidationFinding, ...] = ()
    verification_error: VerificationFailure | None = None


class ValidationRejectedError(ValueError):
    """候选自身 error 或跨记录净新增 error 导致拒绝写入。"""

    def __init__(self, report: ValidationReport) -> None:
        self.report = report
        blocking = sorted(
            (*report.candidate_errors, *report.new_cross_errors),
            key=lambda item: item.sort_key(),
        )
        lines = [f"{v.path}:{v.line}:{v.col}: {v.rule} {v.message}" for v in blocking]
        super().__init__("记录检查失败：\n" + "\n".join(lines))


class VerificationUnavailableError(ValueError):
    """校验基础设施或前提不可用（F1-F10，fail closed）。"""

    def __init__(self, failure: VerificationFailure) -> None:
        self.failure = failure
        super().__init__(failure.message)


class _SnapshotContext(Context):
    """基于单次只读内存快照的窄 Context 适配器，校验期间零额外磁盘 I/O。"""

    def __init__(
        self,
        root: Path,
        rule: Rule,
        files: Iterable[str],
        md_universe: tuple[str, ...],
        bytes_map: dict[str, bytes],
        docs_map: dict[str, ParsedDoc],
    ) -> None:
        super().__init__(root, rule, files=files)
        self._md_universe = md_universe
        self._bytes_map = bytes_map
        self._docs = docs_map

    def glob(self, pattern: str) -> list[str]:
        regex = glob_to_regex(pattern)
        return [path for path in self._md_universe if regex.match(path)]

    def read_bytes(self, path: str) -> bytes:
        if path not in self._bytes_map:
            raise FileNotFoundError(f"快照中不存在路径：{path}")
        return self._bytes_map[path]

    def record(self, path: str) -> ParsedDoc:
        if path not in self._docs:
            self._docs[path] = parse_document(self.read_text(path))
        return self._docs[path]


def _fail(
    candidate_path: str, code: str, message: str, *, rule: str | None = None, path: str | None = None
) -> ValidationReport:
    return ValidationReport(
        ok=False,
        candidate_path=candidate_path,
        verification_error=VerificationFailure(code, message, rule=rule, path=path),
    )


def _unsafe_path_failure(rel: str) -> VerificationFailure:
    return VerificationFailure(
        "unsafe_path",
        f"校验不可用：路径 {rel} 安全检查失败，无法建立完整 ID 上下文",
        path=rel,
    )


def _brain_dir_failure() -> VerificationFailure:
    return VerificationFailure(
        "brain_dir_unavailable",
        "校验不可用：目录 brain 不可用或无法枚举，无法建立完整 ID 上下文",
        path="brain",
    )


def _reg_load_failure(reason: str) -> VerificationFailure:
    return VerificationFailure(
        "registry_load_failed",
        f"校验不可用：无法加载规则表 registry/rules.yaml（{reason}）",
        path="registry/rules.yaml",
    )


def _reg_invalid_failure(detail: str, *, rule: str | None = None, path: str | None = None) -> VerificationFailure:
    return VerificationFailure(
        "registry_invalid",
        f"校验不可用：规则表配置不合法或缺少必需检查（{detail}）",
        rule=rule,
        path=path,
    )


def _decode_context_text(raw: bytes) -> str:
    """与 Context.read_text (brainkit/api.py:130-134) 保持完全一致的解码规则。"""
    return raw.decode("utf-8", errors="replace").removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _valid_glob_pattern(pattern: Any) -> bool:
    return (
        isinstance(pattern, str)
        and bool(pattern)
        and "\\" not in pattern
        and not pattern.startswith("/")
        and _DRIVE_RE.match(pattern) is None
        and ".." not in pattern.split("/")
    )


def _check_candidate_boundary(resolved_root: Path, relative: str) -> VerificationFailure | None:
    if not is_valid_relative_posix(relative):
        return _unsafe_path_failure(relative)
    cur = resolved_root
    for idx, part in enumerate(relative.split("/")):
        cur = cur / part
        try:
            if is_reparse_or_symlink(cur) or not cur.resolve().is_relative_to(resolved_root):
                if idx == 0 and part == "brain":
                    return _brain_dir_failure()
                return _unsafe_path_failure(relative)
        except (OSError, RuntimeError):
            if idx == 0 and part == "brain":
                return _brain_dir_failure()
            return _unsafe_path_failure(relative)
    return None


def _load_safe_registry(resolved_root: Path) -> tuple[Registry | None, VerificationFailure | None]:
    reg_dir = resolved_root / "registry"
    reg_file = reg_dir / "rules.yaml"
    try:
        if is_reparse_or_symlink(reg_dir) or is_reparse_or_symlink(reg_file):
            return None, _reg_load_failure("路径为链接或重解析点")
        st = reg_file.lstat()
        if not stat.S_ISREG(st.st_mode):
            return None, _reg_load_failure("不是普通文件")
        if not reg_file.resolve().is_relative_to(resolved_root):
            return None, _reg_load_failure("路径越界")
    except FileNotFoundError:
        return None, _reg_load_failure("文件不存在")
    except (OSError, RuntimeError):
        return None, _reg_load_failure("无法访问")

    try:
        return load_registry(reg_file), None
    except UnicodeDecodeError:
        return None, _reg_load_failure("非合法 UTF-8 编码")
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return None, _reg_load_failure(reason)


def _validate_and_load_rules(
    registry: Registry, candidate_path: str
) -> tuple[list[tuple[Rule, str, CheckFn, tuple[re.Pattern[str], ...]]] | None, VerificationFailure | None]:
    raw_rules: list[dict[str, Any]] | None = None
    if isinstance(registry.raw, dict) and isinstance(registry.raw.get("rules"), list):
        cand = registry.raw["rules"]
        if len(cand) == len(registry.rules) and all(isinstance(x, dict) for x in cand):
            raw_rules = cand

    seen_ids: set[str] = set()
    active_entries: list[tuple[Rule, dict[str, Any] | None]] = []
    for idx, rule in enumerate(registry.rules):
        raw_item = raw_rules[idx] if raw_rules is not None else None
        if not rule.id or rule.id in seen_ids:
            return None, _reg_invalid_failure(f"规则 id 缺失或重复：{rule.id}", rule=rule.id or None)
        seen_ids.add(rule.id)

        if rule.id.startswith(("REC-", "FMT-")):
            raw_status = raw_item.get("status") if raw_item is not None else rule.status
            if raw_status not in _VALID_STATUSES:
                return None, _reg_invalid_failure(f"{rule.id} 的 status 非法", rule=rule.id)
            if rule.status == "active":
                active_entries.append((rule, raw_item))

    if not active_entries:
        return None, _reg_invalid_failure("缺少 active REC/FMT 规则")

    loaded: list[tuple[Rule, str, CheckFn, tuple[re.Pattern[str], ...]]] = []
    candidate_covered_by_rec = False
    for rule, raw_item in active_entries:
        severity = raw_item.get("severity") if raw_item is not None else rule.severity
        if severity not in _VALID_SEVERITIES or rule.severity not in _VALID_SEVERITIES:
            return None, _reg_invalid_failure(f"{rule.id} 的 severity 非法", rule=rule.id)

        raw_paths = raw_item.get("paths") if raw_item is not None else list(rule.paths)
        if not isinstance(raw_paths, list) or not raw_paths or not all(_valid_glob_pattern(p) for p in raw_paths):
            return None, _reg_invalid_failure(f"{rule.id} 的 paths 非法", rule=rule.id)

        classification = RULE_CLASSIFICATION.get(rule.id)
        if classification is None or classification[0] != rule.check:
            return None, VerificationFailure(
                "unclassified_rule",
                f"校验不可用：存在未分类的 active 规则 {rule.id}（check={rule.check}），拒绝未经验证的写入",
                rule=rule.id,
            )
        _, scope_kind = classification

        try:
            parts = rule.check.split(":")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ValueError("invalid check path")
            func = getattr(importlib.import_module(parts[0]), parts[1])
            if not callable(func):
                raise TypeError("not callable")
        except Exception:  # noqa: BLE001 - F9: 任何动态导入/解析异常一律 fail closed
            return None, VerificationFailure(
                "rule_import_failed",
                f"校验不可用：规则 {rule.id} 的检查函数无法加载",
                rule=rule.id,
            )

        regexes = tuple(glob_to_regex(p) for p in rule.paths)
        if rule.id.startswith("REC-") and any(rx.match(candidate_path) for rx in regexes):
            candidate_covered_by_rec = True
        loaded.append((rule, scope_kind, func, regexes))

    if not candidate_covered_by_rec:
        return None, _reg_invalid_failure(
            f"候选路径 {candidate_path} 未被任何 active REC 规则覆盖", path=candidate_path
        )
    return loaded, None


def _safe_walk_brain_markdown(
    resolved_root: Path,
) -> tuple[list[tuple[str, Path]] | None, VerificationFailure | None]:
    """安全遍历 brain/ 下所有 .md 路径；显式捕获目录/链接/非普通文件故障，零读取非 .md 文件。"""
    brain_dir = resolved_root / "brain"
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    try:
        if is_reparse_or_symlink(brain_dir):
            return None, _brain_dir_failure()
        try:
            st = brain_dir.lstat()
        except FileNotFoundError:
            return [], None
        if not stat.S_ISDIR(st.st_mode) or not brain_dir.resolve().is_relative_to(resolved_root):
            return None, _brain_dir_failure()
    except (OSError, RuntimeError):
        return None, _brain_dir_failure()

    md_entries: list[tuple[str, Path]] = []
    stack: list[tuple[Path, str]] = [(brain_dir, "brain")]
    while stack:
        dir_path, rel_dir = stack.pop()
        try:
            with os.scandir(dir_path) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            if rel_dir == "brain":
                return None, _brain_dir_failure()
            return None, VerificationFailure(
                "directory_unreadable",
                f"校验不可用：目录 {rel_dir} 无法枚举，无法建立完整 ID 上下文",
                path=rel_dir,
            )

        subdirs: list[tuple[Path, str]] = []
        for entry in entries:
            child_rel = f"{rel_dir}/{entry.name}"
            child_path = dir_path / entry.name
            try:
                lstat_res = entry.stat(follow_symlinks=False)
            except OSError:
                return None, _unsafe_path_failure(child_rel)

            is_link = stat.S_ISLNK(lstat_res.st_mode) or bool(
                reparse_flag and ((getattr(lstat_res, "st_file_attributes", 0) or 0) & reparse_flag)
            )
            if is_link:
                try:
                    if not child_path.resolve().is_relative_to(resolved_root):
                        raise ValueError("outside root")
                    target_st = child_path.stat()
                except (OSError, RuntimeError, ValueError):
                    return None, _unsafe_path_failure(child_rel)
                if stat.S_ISDIR(target_st.st_mode):
                    return None, _unsafe_path_failure(child_rel)
                if child_rel.endswith(".md"):
                    if not stat.S_ISREG(target_st.st_mode):
                        return None, _unsafe_path_failure(child_rel)
                    md_entries.append((child_rel, child_path))
                continue

            if stat.S_ISDIR(lstat_res.st_mode):
                if entry.name not in SKIP_DIRS:
                    subdirs.append((child_path, child_rel))
                continue

            if child_rel.endswith(".md"):
                if not stat.S_ISREG(lstat_res.st_mode):
                    return None, _unsafe_path_failure(child_rel)
                md_entries.append((child_rel, child_path))

        stack.extend(reversed(subdirs))

    md_entries.sort(key=lambda item: item[0])
    return md_entries, None


def _parse_doc_fail_closed(raw: bytes, rel: str) -> tuple[ParsedDoc | None, VerificationFailure | None]:
    try:
        return parse_document(_decode_context_text(raw)), None
    except Exception:  # noqa: BLE001 - F10: 任何未预期解析异常一律 fail closed
        return None, VerificationFailure(
            "rule_execution_error",
            f"校验不可用：身份来源 {rel} 解析异常，拒绝写入",
            path=rel,
        )


def _run_rule_checked(
    check_fn: CheckFn, ctx: _SnapshotContext, rule: Rule
) -> tuple[list[Violation] | None, VerificationFailure | None]:
    try:
        raw_hits = list(check_fn(ctx))
    except Exception:  # noqa: BLE001 - F10: 任何规则执行异常一律 fail closed
        return None, VerificationFailure(
            "rule_execution_error",
            f"校验不可用：规则 {rule.id} 执行异常，拒绝写入",
            rule=rule.id,
        )
    if any(not isinstance(hit, Violation) for hit in raw_hits):
        return None, VerificationFailure(
            "rule_execution_error",
            f"校验不可用：规则 {rule.id} 执行异常，拒绝写入",
            rule=rule.id,
        )
    return raw_hits, None


def _to_finding(hit: Violation, severity: str, scope: str) -> ValidationFinding:
    return ValidationFinding(hit.rule, hit.path, hit.line, hit.col, hit.message, hit.key, severity, scope)


def _diff_cross_hits(
    before_hits: list[Violation],
    after_hits: list[Violation],
    severity: str,
    new_cross_errors: list[ValidationFinding],
    warnings: list[ValidationFinding],
    preexisting: list[ValidationFinding],
    resolved: list[ValidationFinding],
) -> None:
    before_groups: dict[tuple[str, str, str], list[Violation]] = defaultdict(list)
    after_groups: dict[tuple[str, str, str], list[Violation]] = defaultdict(list)
    for hit in before_hits:
        before_groups[(hit.rule, hit.path, hit.key)].append(hit)
    for hit in after_hits:
        after_groups[(hit.rule, hit.path, hit.key)].append(hit)

    for key in sorted(set(before_groups) | set(after_groups)):
        b_list = sorted(before_groups.get(key, ()), key=lambda v: v.sort_key())
        a_list = sorted(after_groups.get(key, ()), key=lambda v: v.sort_key())
        b_cnt, a_cnt = len(b_list), len(a_list)
        delta_plus = max(a_cnt - b_cnt, 0)
        delta_minus = max(b_cnt - a_cnt, 0)
        pre_cnt = min(a_cnt, b_cnt)

        if delta_plus > 0:
            bucket = new_cross_errors if severity == "error" else warnings
            bucket.extend(_to_finding(hit, severity, "cross_new") for hit in a_list[-delta_plus:])
        if pre_cnt > 0:
            preexisting.extend(_to_finding(hit, severity, "cross_preexisting") for hit in a_list[:pre_cnt])
        if delta_minus > 0:
            resolved.extend(_to_finding(hit, severity, "cross_resolved") for hit in b_list[-delta_minus:])


def _load_snapshot_docs(
    md_entries: list[tuple[str, Path]], relative: str, before_bytes: bytes | None
) -> tuple[dict[str, ParsedDoc], bytes | None, VerificationFailure | None]:
    other_docs: dict[str, ParsedDoc] = {}
    disk_candidate_bytes: bytes | None = None
    for rel, full_path in md_entries:
        if rel == relative and before_bytes is not None:
            continue
        try:
            raw = full_path.read_bytes()
        except OSError:
            return (
                {},
                None,
                VerificationFailure(
                    "id_source_unreadable",
                    f"校验不可用：无法读取身份来源 {rel}，无法确认记录 ID 唯一性",
                    path=rel,
                ),
            )
        if rel == relative:
            disk_candidate_bytes = raw
            continue
        doc, parse_fail = _parse_doc_fail_closed(raw, rel)
        if parse_fail is not None or doc is None:
            return {}, None, parse_fail
        other_docs[rel] = doc
    return other_docs, disk_candidate_bytes, None


def validate_candidate(
    root: Path | str,
    relative: str,
    after_bytes: bytes,
    *,
    before_bytes: bytes | None = None,
    registry: Registry | None = None,
) -> ValidationReport:
    """只读候选验证内核：单次快照、本地与跨记录前后计数差分，任何前提缺失一律 fail closed。"""
    from brainkit.mcp.records import extract_doc_identity

    try:
        resolved_root = Path(root).resolve()
        if not stat.S_ISDIR(resolved_root.stat().st_mode):
            return _fail(relative, "root_unavailable", "校验不可用：仓库根目录不可用")
    except (OSError, RuntimeError):
        return _fail(relative, "root_unavailable", "校验不可用：仓库根目录不可用")

    if (boundary_fail := _check_candidate_boundary(resolved_root, relative)) is not None:
        return ValidationReport(ok=False, candidate_path=relative, verification_error=boundary_fail)

    if registry is None:
        registry, reg_fail = _load_safe_registry(resolved_root)
        if reg_fail is not None or registry is None:
            return ValidationReport(ok=False, candidate_path=relative, verification_error=reg_fail)

    loaded_rules, rules_fail = _validate_and_load_rules(registry, relative)
    if rules_fail is not None or loaded_rules is None:
        return ValidationReport(ok=False, candidate_path=relative, verification_error=rules_fail)

    md_entries, walk_fail = _safe_walk_brain_markdown(resolved_root)
    if walk_fail is not None or md_entries is None:
        return ValidationReport(ok=False, candidate_path=relative, verification_error=walk_fail)

    other_docs, disk_candidate_bytes, load_fail = _load_snapshot_docs(md_entries, relative, before_bytes)
    if load_fail is not None:
        return ValidationReport(ok=False, candidate_path=relative, verification_error=load_fail)

    effective_before = before_bytes if before_bytes is not None else disk_candidate_bytes
    before_doc: ParsedDoc | None = None
    if effective_before is not None:
        before_doc, parse_fail = _parse_doc_fail_closed(effective_before, relative)
        if parse_fail is not None:
            return ValidationReport(ok=False, candidate_path=relative, verification_error=parse_fail)

    after_doc, after_fail = _parse_doc_fail_closed(after_bytes, relative)
    if after_fail is not None or after_doc is None:
        return ValidationReport(ok=False, candidate_path=relative, verification_error=after_fail)

    other_paths = sorted(other_docs)
    ids_before: dict[str, set[str]] = defaultdict(set)
    reverse_refs: dict[str, set[str]] = defaultdict(set)
    for rel in other_paths:
        doc_id, refs = extract_doc_identity(other_docs[rel])
        if doc_id is not None:
            ids_before[doc_id].add(rel)
        for _, target_id in refs:
            reverse_refs[target_id].add(rel)

    ids_after: dict[str, set[str]] = {k: set(v) for k, v in ids_before.items()}
    id_old = extract_doc_identity(before_doc)[0] if before_doc is not None else None
    if id_old is not None:
        ids_before[id_old].add(relative)
    id_new = extract_doc_identity(after_doc)[0]
    if id_new is not None:
        ids_after.setdefault(id_new, set()).add(relative)

    before_universe = tuple(sorted((*other_paths, relative))) if before_doc is not None else tuple(other_paths)
    after_universe = tuple(sorted((*other_paths, relative)))
    before_bytes_map = {relative: effective_before} if effective_before is not None else {}
    after_bytes_map = {relative: after_bytes}

    def make_ctx(rule: Rule, files: Iterable[str], *, after: bool) -> _SnapshotContext:
        docs_view = dict(other_docs)
        if after:
            docs_view[relative] = after_doc
            return _SnapshotContext(resolved_root, rule, files, after_universe, after_bytes_map, docs_view)
        if before_doc is not None:
            docs_view[relative] = before_doc
        return _SnapshotContext(resolved_root, rule, files, before_universe, before_bytes_map, docs_view)

    candidate_errors: list[ValidationFinding] = []
    new_cross_errors: list[ValidationFinding] = []
    warnings: list[ValidationFinding] = []
    preexisting: list[ValidationFinding] = []
    resolved: list[ValidationFinding] = []
    changed_ref_ids = (set(ids_before) - set(ids_after)) | (set(ids_after) - set(ids_before))

    for rule, scope_kind, check_fn, regexes in loaded_rules:
        if any(rx.match(relative) for rx in regexes):
            cand_hits, exec_fail = _run_rule_checked(check_fn, make_ctx(rule, [relative], after=True), rule)
            if exec_fail is not None or cand_hits is None:
                return ValidationReport(ok=False, candidate_path=relative, verification_error=exec_fail)
            bucket = candidate_errors if rule.severity == "error" else warnings
            bucket.extend(_to_finding(hit, rule.severity, "candidate") for hit in cand_hits)

        if scope_kind == "cross_id":
            match_other = {p for p in other_paths if any(rx.match(p) for rx in regexes)}
            affected = (ids_before.get(id_old, set()) if id_old else set()) | (
                ids_after.get(id_new, set()) if id_new else set()
            )
            p_other = sorted((affected - {relative}) & match_other)
        elif scope_kind == "cross_ref":
            match_other = {p for p in other_paths if any(rx.match(p) for rx in regexes)}
            p_other = sorted(
                {p for target_id in changed_ref_ids for p in reverse_refs.get(target_id, ()) if p in match_other}
            )
        else:
            p_other = []

        if p_other:
            before_hits, fail_b = _run_rule_checked(check_fn, make_ctx(rule, p_other, after=False), rule)
            if fail_b is not None or before_hits is None:
                return ValidationReport(ok=False, candidate_path=relative, verification_error=fail_b)
            after_hits, fail_a = _run_rule_checked(check_fn, make_ctx(rule, p_other, after=True), rule)
            if fail_a is not None or after_hits is None:
                return ValidationReport(ok=False, candidate_path=relative, verification_error=fail_a)
            _diff_cross_hits(
                before_hits, after_hits, rule.severity, new_cross_errors, warnings, preexisting, resolved
            )

    for group in (candidate_errors, new_cross_errors, warnings, preexisting, resolved):
        group.sort(key=lambda f: f.sort_key())

    return ValidationReport(
        ok=not candidate_errors and not new_cross_errors,
        candidate_path=relative,
        candidate_errors=tuple(candidate_errors),
        new_cross_errors=tuple(new_cross_errors),
        warnings=tuple(warnings),
        preexisting_diagnostics=tuple(preexisting),
        resolved_diagnostics=tuple(resolved),
        verification_error=None,
    )


def validate(root: Path | str, relative: str, content: bytes) -> ValidationReport:
    """兼容既有调用签名的候选验证包装；通过时返回 ValidationReport，拒绝或不可用时抛出 ValueError 子类。"""
    report = validate_candidate(root, relative, content)
    if report.verification_error is not None:
        raise VerificationUnavailableError(report.verification_error)
    if not report.ok:
        raise ValidationRejectedError(report)
    return report
