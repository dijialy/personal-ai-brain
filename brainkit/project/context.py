"""跨客户端项目上下文聚合、cwd 匹配与项目内技能发现。"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from brainkit.frontmatter import parse_document
from brainkit.gen.cli import linked, linked_parent
from brainkit.mcp.records import ReadError, ScanIssue, SearchableRecord, scan_searchable
from brainkit.project.sync import scan_skill_dir, sync_project

AUTHORITY_NOTE = "分量优先级：全局/项目规则 > active 记录 > draft 记录（草稿仅供参考，风险操作前须核实）"
UNMATCHED_HINT = "未匹配到已注册项目，可运行 python -m brainkit project init <路径> 注册。"


@dataclass(frozen=True)
class SkillRef:
    name: str
    description: str
    path: str
    source: str
    clients: tuple[str, ...]


@dataclass(frozen=True)
class EntryFileStatus:
    path: str
    kind: str
    status: str


@dataclass(frozen=True)
class ProjectSummary:
    id: str
    title: str
    status: str
    root: str | None
    root_exists: bool
    updated: str | None
    path: str
    record_count: int
    active_count: int
    draft_count: int
    skill_count: int


def normalize_fs_path(raw: str) -> str:
    """规范化本地文件系统路径用于比较，展开短路径（如 Windows 8.3）并去掉末尾分隔符。"""
    candidate = os.path.abspath(raw)
    try:
        candidate = str(Path(candidate).resolve(strict=False))
    except (OSError, RuntimeError):
        pass
    norm = os.path.normcase(candidate)
    drive, tail = os.path.splitdrive(norm)
    stripped_tail = tail.rstrip("/\\")
    if not stripped_tail:
        return drive + (os.sep if tail else "")
    return drive + stripped_tail


def is_subpath(child_norm: str, parent_norm: str) -> bool:
    """判断已规范化的 child_norm 是否等于或严格位于 parent_norm 目录内。"""
    if not child_norm or not parent_norm:
        return False
    if child_norm == parent_norm:
        return True
    prefix = parent_norm if parent_norm.endswith(os.sep) else parent_norm + os.sep
    return child_norm.startswith(prefix)


def match_project_by_cwd(projects: Sequence[SearchableRecord], cwd: str) -> SearchableRecord | None:
    """按 cwd 匹配最具体的非废弃项目记录（最长 root 优先，其次 active 优先，再次 id 升序）。"""
    norm_cwd = normalize_fs_path(cwd)
    matches: list[tuple[str, SearchableRecord]] = []
    for item in projects:
        if item.type != "project" or item.status == "deprecated" or not item.root or not item.root.strip():
            continue
        try:
            norm_root = normalize_fs_path(item.root)
        except (OSError, ValueError):
            continue
        if is_subpath(norm_cwd, norm_root):
            matches.append((norm_root, item))
    if not matches:
        return None
    matches.sort(key=lambda pair: (-len(pair[0]), pair[1].status != "active", pair[1].id))
    return matches[0][1]


def _real_dir_path(raw_root: str | None) -> Path | None:
    if not raw_root or not raw_root.strip():
        return None
    try:
        abs_root = Path(os.path.abspath(raw_root))
        if linked(abs_root) or linked_parent(abs_root) or not abs_root.is_dir():
            return None
        return abs_root.resolve()
    except (OSError, ValueError):
        return None


def _safe_utf8_text(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        candidate.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return candidate


_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _fallback_skill_meta(text: str, folder_name: str) -> tuple[str, str]:
    """对仅因 description 含未加引号冒号导致严格 YAML 失败的 SKILL.md 做安全单行回退提取。"""
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return folder_name, ""
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return folder_name, ""
    skill_name = folder_name
    description = ""
    for raw_line in lines[1:end]:
        if raw_line[:1].isspace() or ":" not in raw_line:
            continue
        key, _, val = raw_line.partition(":")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1].strip()
        clean = _safe_utf8_text(val)
        if not clean:
            continue
        if key == "name":
            if _SKILL_NAME_RE.fullmatch(clean) is None:
                return folder_name, ""
            skill_name = clean
        elif key == "description":
            if clean.startswith(("[", "{")):
                continue
            description = clean
    return skill_name, description


def _parse_skill_meta(skill_md: Path, folder_name: str) -> tuple[str, str]:
    try:
        text = skill_md.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeDecodeError):
        return folder_name, ""
    doc = parse_document(text)
    if doc.data is None or doc.error is not None:
        return _fallback_skill_meta(text, folder_name)
    skill_name = _safe_utf8_text(doc.data.get("name")) or folder_name
    description = _safe_utf8_text(doc.data.get("description")) or ""
    return skill_name, description


def _skill_sources(root: Path) -> Iterator[tuple[Path, str, tuple[str, ...]]]:
    agents_skills = scan_skill_dir(root, ".agents")
    claude_skills = scan_skill_dir(root, ".claude")
    gemini_skills = scan_skill_dir(root, ".gemini")
    for folder, skill_md in agents_skills.items():
        clients = {"antigravity", "codex"}
        if folder in claude_skills:
            clients.add("claude")
        if folder in gemini_skills:
            clients.add("gemini")
        yield skill_md, "agents", tuple(sorted(clients))
    for folder, skill_md in claude_skills.items():
        if folder not in agents_skills:
            yield skill_md, "claude-only", ("claude",)
    for folder, skill_md in gemini_skills.items():
        if folder not in agents_skills:
            yield skill_md, "gemini-only", ("antigravity", "gemini")


def discover_project_skills(project_root: Path) -> tuple[SkillRef, ...]:
    """只读发现项目内技能（.agents/skills 为主，补充仅存在于 .claude 或 .gemini 的孤立技能）。"""
    resolved = _real_dir_path(str(project_root))
    if resolved is None:
        return ()
    results: list[SkillRef] = []
    for skill_md, source, clients in _skill_sources(resolved):
        name, description = _parse_skill_meta(skill_md, skill_md.parent.name)
        results.append(
            SkillRef(
                name=name,
                description=description,
                path=skill_md.relative_to(resolved).as_posix(),
                source=source,
                clients=clients,
            )
        )

    return tuple(results)


def _inspect_entry_files(project_root: Path) -> tuple[EntryFileStatus, ...]:
    sync_items = sync_project(project_root, write=False)
    agents_md = project_root / "AGENTS.md"
    agents_status = "ok" if (not linked(agents_md) and agents_md.is_file()) else "missing"

    claude_item = next((i for i in sync_items if i["kind"] == "rules_bridge"), None)
    claude_status = claude_item["status"] if claude_item is not None else "missing"

    agents_skills_dir = project_root / ".agents" / "skills"
    agents_skills_ok = (
        not linked(agents_skills_dir)
        and not linked_parent(agents_skills_dir)
        and agents_skills_dir.is_dir()
    )
    agents_skills_status = "ok" if agents_skills_ok else "missing"

    skill_bridges = [
        item for item in sync_items if item["kind"] == "skill_bridge" and item["status"] != "orphan"
    ]
    claude_skills_dir = project_root / ".claude" / "skills"
    claude_skills_exists = (
        not linked(claude_skills_dir)
        and not linked_parent(claude_skills_dir)
        and claude_skills_dir.is_dir()
    )
    if not skill_bridges:
        claude_skills_status = "ok"
    elif not claude_skills_exists:
        claude_skills_status = "missing"
    elif all(item["status"] == "ok" for item in skill_bridges):
        claude_skills_status = "ok"
    else:
        claude_skills_status = "stale"

    return (
        EntryFileStatus(path="AGENTS.md", kind="rules_source", status=agents_status),
        EntryFileStatus(path="CLAUDE.md", kind="rules_bridge", status=claude_status),
        EntryFileStatus(path=".agents/skills", kind="skills_source", status=agents_skills_status),
        EntryFileStatus(path=".claude/skills", kind="skills_bridge", status=claude_skills_status),
    )


def _scan_brain_records(
    brain_root: Path,
) -> tuple[dict[str, list[SearchableRecord]], list[SearchableRecord], Counter[str]]:
    counts: Counter[str] = Counter()
    by_project: dict[str, list[SearchableRecord]] = defaultdict(list)
    projects: list[SearchableRecord] = []
    for item in scan_searchable(Path(brain_root)):
        if isinstance(item, ScanIssue):
            counts[item.kind] += 1
            continue
        if item.status == "deprecated":
            continue
        for project_id in set(item.projects):
            if project_id != item.id:
                by_project[project_id].append(item)
        if item.type == "project":
            projects.append(item)
    projects.sort(key=lambda p: (p.status != "active", p.id))
    return by_project, projects, counts


def list_projects(brain_root: Path) -> dict[str, Any]:
    """列出所有非废弃已注册项目及其记录与技能统计。"""
    by_project, projects, counts = _scan_brain_records(brain_root)
    summaries: list[dict[str, Any]] = []
    for prj in projects:
        related = by_project.get(prj.id, [])
        active_count = sum(1 for r in related if r.status == "active")
        draft_count = sum(1 for r in related if r.status == "draft")
        real_root = _real_dir_path(prj.root)
        root_exists = real_root is not None
        skill_count = sum(1 for _ in _skill_sources(real_root)) if real_root is not None else 0
        summary = ProjectSummary(
            id=prj.id,
            title=prj.title,
            status=prj.status,
            root=prj.root,
            root_exists=root_exists,
            updated=prj.updated,
            path=prj.path,
            record_count=len(related),
            active_count=active_count,
            draft_count=draft_count,
            skill_count=skill_count,
        )
        summaries.append(asdict(summary))
    result: dict[str, Any] = {"projects": summaries}
    if counts:
        result.update(partial=True, diagnostics=dict(counts))
    return result


def _record_header(item: SearchableRecord) -> dict[str, Any]:
    return {
        "id": item.id,
        "title": item.title,
        "status": item.status,
        "confidence": item.confidence,
        "updated": item.updated,
        "path": item.path,
    }


def build_project_context(
    brain_root: Path,
    *,
    project: str | None = None,
    cwd: str | None = None,
    include_drafts: bool = True,
    limit: int = 20,
    compact: bool = False,
) -> dict[str, Any]:
    """聚合单个项目的 Brain 记忆/知识/经验记录、项目内技能与客户端入口文件状态。"""
    if limit < 1:
        raise ValueError("limit 必须大于零")
    project_clean = project.strip() if isinstance(project, str) else None
    cwd_clean = cwd.strip() if isinstance(cwd, str) else None
    if not project_clean and not cwd_clean:
        raise ValueError("请提供 project 或 cwd 参数")

    effective_limit = min(limit, 50)
    by_project, projects, counts = _scan_brain_records(brain_root)
    result: dict[str, Any] = {}
    if compact:
        result["compact"] = True
    if counts:
        result.update(partial=True, diagnostics=dict(counts))

    if project_clean:
        target_id = project_clean if "." in project_clean else f"prj.{project_clean}"
        matched = next((p for p in projects if p.id == target_id), None)
        if matched is None:
            if compact:
                raise ReadError(f"未找到项目记录：{project_clean}（已注册 {len(projects)} 个项目）")
            available_ids = [p.id for p in projects]
            raise ReadError(
                f"未找到项目记录：{project_clean}（已注册：{', '.join(available_ids) or '无'}）"
            )
    else:
        assert cwd_clean is not None
        matched = match_project_by_cwd(projects, cwd_clean)
        if matched is None:
            result.update(matched=False, cwd=cwd_clean, hint=UNMATCHED_HINT)
            if compact:
                result["available_projects_total"] = len(projects)
            else:
                result["available_projects"] = [
                    {"id": p.id, "title": p.title, "status": p.status, "root": p.root}
                    for p in projects
                ]
            return result

    allowed_statuses = {"active", "draft"} if include_drafts else {"active"}
    related = [item for item in by_project.get(matched.id, []) if item.status in allowed_statuses]
    related.sort(key=lambda item: item.id)
    related.sort(key=lambda item: item.updated or "", reverse=True)
    related.sort(key=lambda item: item.status != "active")
    real_root = _real_dir_path(matched.root)
    skills = discover_project_skills(real_root) if real_root is not None else ()
    profile = _record_header(matched)
    profile.update(root=matched.root, root_exists=real_root is not None)
    if not compact:
        profile.update(tags=list(matched.tags), body=matched.body)
    records = []
    for item in related[:effective_limit]:
        row = _record_header(item)
        row["type"] = item.type
        if not compact:
            row.update(tags=list(item.tags), applies_when=item.applies_when, snippet=item.body.strip()[:240])
        records.append(row)
    result.update(
        matched=True,
        authority_note=AUTHORITY_NOTE,
        project=profile,
        records=records,
        records_total=len(related),
    )
    if compact:
        result["skills"] = [{"name": s.name, "path": s.path} for s in skills]
    else:
        result["skills"] = [
            {
                "name": s.name,
                "description": s.description,
                "path": s.path,
                "source": s.source,
                "clients": list(s.clients),
            }
            for s in skills
        ]
        entries = _inspect_entry_files(real_root) if real_root is not None else ()
        result["entry_files"] = [asdict(entry) for entry in entries]
    return result
