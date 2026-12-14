"""项目级入口桥接同步与项目记录初始化；不跟随符号链接或目录联接。"""

from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from brainkit.api import SKIP_DIRS
from brainkit.gen.cli import digest, linked, linked_parent
from brainkit.mcp.records import target
from brainkit.mcp.tx import apply_locked_record_create

KH_GENERATED_MARK = "<!-- generated-by: kamioj-harness"
BRAIN_SKILL_MARK_PREFIX = "<!-- brainkit-project-skill:"

_SKILL_MARK_RE = re.compile(
    r"^<!-- brainkit-project-skill: source=\.agents/skills/([^ ]+) sha256=([0-9a-f]{64}) -->$"
)
_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def _normalize_bytes(raw: bytes) -> bytes:
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _extract_frontmatter_block(text: str) -> str | None:
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return None
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None or not any(line.strip() for line in lines[1:end]):
        return None
    return "\n".join(lines[: end + 1]) + "\n"


def _bridge_body(name: str) -> str:
    return (
        f"The body is at `.agents/skills/{name}/SKILL.md` in the repo root "
        "(shared across Codex, Antigravity, and Claude Code). "
        "Read it first before applying this skill.\n"
    )


def render_claude_skill_bridge(name: str, source_skill_bytes: bytes) -> bytes:
    """将 `.agents/skills/<name>/SKILL.md` 渲染为 Claude Code 薄桥接文件（UTF-8 LF）。"""
    normalized = _normalize_bytes(source_skill_bytes)
    text = normalized.decode("utf-8", errors="replace")
    frontmatter = _extract_frontmatter_block(text)
    if frontmatter is None:
        minimal = yaml.safe_dump(
            {"name": name, "description": f"Project skill {name}"},
            allow_unicode=True,
            sort_keys=False,
        )
        frontmatter = f"---\n{minimal}---\n"
    sha = digest(normalized)
    rendered = (
        f"{frontmatter}"
        f"{BRAIN_SKILL_MARK_PREFIX} source=.agents/skills/{name} sha256={sha} -->\n\n"
        f"{_bridge_body(name)}"
    )
    return rendered.encode("utf-8")


def _resolve_real_project_dir(project_root: Path) -> Path:
    abs_root = Path(os.path.abspath(project_root))
    if linked(abs_root) or linked_parent(abs_root):
        raise ValueError(f"项目目录包含符号链接或目录联接，拒绝操作：{project_root}")
    if not abs_root.exists() or not abs_root.is_dir():
        raise ValueError(f"项目目录不存在或不是目录：{project_root}")
    return abs_root.resolve()


def _has_non_dir_ancestor(target_path: Path, root: Path) -> bool:
    current = target_path.parent
    while current != root and current != current.parent:
        if current.exists() and not current.is_dir():
            return True
        current = current.parent
    return False


def _skill_bridge_state(
    target_path: Path, root: Path, name: str, expected: bytes, expected_sha: str
) -> str:
    if _has_non_dir_ancestor(target_path, root):
        return "unmanaged"
    if linked_parent(target_path) or linked(target_path):
        return "unmanaged"
    if not target_path.exists():
        return "missing"
    if not target_path.is_file():
        return "unmanaged"
    raw = target_path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "unmanaged"
    if KH_GENERATED_MARK in text:
        return "ok"
    if BRAIN_SKILL_MARK_PREFIX not in text:
        return "unmanaged"
    if raw == expected:
        return "ok"
    if b"\r" in raw:
        return "drift"
    fm = _extract_frontmatter_block(text)
    if fm is None:
        return "drift"
    rest = text[len(fm) :]
    marker_line, sep, after_marker = rest.partition("\n")
    if not sep:
        return "drift"
    match = _SKILL_MARK_RE.fullmatch(marker_line)
    if match is None or match.group(1) != name:
        return "drift"
    if after_marker != "\n" + _bridge_body(name):
        return "drift"
    if match.group(2) == expected_sha:
        return "drift"
    return "stale"


def scan_skill_dir(root: Path, client_dir: str) -> dict[str, Path]:
    skills_dir = root / client_dir / "skills"
    if (
        not skills_dir.exists()
        or linked(skills_dir)
        or linked_parent(skills_dir)
        or not skills_dir.is_dir()
    ):
        return {}
    try:
        if not skills_dir.resolve().is_relative_to(root):
            return {}
    except (OSError, RuntimeError):
        return {}
    found: dict[str, Path] = {}
    for child in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if linked(child) or not child.is_dir():
            continue
        skill_md = child / "SKILL.md"
        if linked(skill_md) or not skill_md.is_file():
            continue
        try:
            if not skill_md.resolve().is_relative_to(root):
                continue
        except (OSError, RuntimeError):
            continue
        found[child.name] = skill_md
    return found


def sync_project(project_root: Path, *, write: bool = False) -> list[dict[str, Any]]:
    """检查或同步项目级桥接文件（CLAUDE.md 与 .claude/skills/*）；绝不覆盖手写或外部链接。"""
    root = _resolve_real_project_dir(project_root)
    items: list[dict[str, Any]] = []

    agents_md = root / "AGENTS.md"
    claude_md = root / "CLAUDE.md"
    if linked(agents_md) or not agents_md.is_file():
        claude_status = "skipped_no_agents"
    elif linked_parent(claude_md) or linked(claude_md):
        claude_status = "refused" if write else "unmanaged"
    elif not claude_md.exists():
        if write:
            claude_md.write_bytes(b"@AGENTS.md\n")
            claude_status = "ok"
        else:
            claude_status = "missing"
    elif not claude_md.is_file():
        claude_status = "refused" if write else "unmanaged"
    else:
        try:
            claude_text = claude_md.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            claude_text = ""
        if "@AGENTS.md" in claude_text:
            claude_status = "ok"
        else:
            claude_status = "refused" if write else "unmanaged"

    items.append(
        {
            "kind": "rules_bridge",
            "name": "CLAUDE.md",
            "path": str(claude_md),
            "status": claude_status,
        }
    )

    canonical = scan_skill_dir(root, ".agents")
    claude_skills_dir = root / ".claude" / "skills"

    for name, source_md in sorted(canonical.items()):
        target_md = claude_skills_dir / name / "SKILL.md"
        source_bytes = source_md.read_bytes()
        expected_sha = digest(_normalize_bytes(source_bytes))
        expected = render_claude_skill_bridge(name, source_bytes)
        st = _skill_bridge_state(target_md, root, name, expected, expected_sha)
        if write and st != "ok":
            if st in ("missing", "stale") and not linked_parent(target_md) and not linked(target_md):
                target_md.parent.mkdir(parents=True, exist_ok=True)
                if linked_parent(target_md) or linked(target_md):
                    st = "refused"
                else:
                    target_md.write_bytes(expected)
                    st = _skill_bridge_state(target_md, root, name, expected, expected_sha)
            else:
                st = "refused"
        items.append(
            {
                "kind": "skill_bridge",
                "name": name,
                "path": str(target_md),
                "status": st,
            }
        )

    for name, skill_md in scan_skill_dir(root, ".claude").items():
        if name in canonical:
            continue
        try:
            text = skill_md.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if BRAIN_SKILL_MARK_PREFIX in text:
            items.append(
                {"kind": "skill_bridge", "name": name, "path": str(skill_md), "status": "orphan"}
            )

    items.sort(key=lambda item: (item["kind"], item["name"]))
    return items


def slugify_project_name(name: str) -> str:
    """将项目目录名规范化为合法 ASCII slug（最长 64 字符）。"""
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    cleaned = cleaned[:64].rstrip("-")
    if not cleaned or _SLUG_RE.fullmatch(cleaned) is None:
        raise ValueError(f"无法从名称生成合法 slug：{name!r}，请用 --slug 指定小写字母数字与连字符")
    return cleaned


def _detect_readme_title(project_root: Path) -> str | None:
    readme = project_root / "README.md"
    if linked(readme) or not readme.is_file():
        return None
    try:
        text = _normalize_bytes(readme.read_bytes()).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    in_fence = False
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and line.startswith("# "):
            heading = line[2:].strip()
            if heading:
                return heading[:120].strip()
    return None


def _detect_top_dirs(project_root: Path) -> list[str]:
    dirs: list[str] = []
    for child in sorted(project_root.iterdir(), key=lambda p: p.name.casefold()):
        if child.name.startswith(".") or child.name in SKIP_DIRS:
            continue
        if linked(child) or not child.is_dir():
            continue
        dirs.append(child.name)
    return dirs[:15]


def init_project_record(
    brain_root: Path,
    project_root: Path,
    *,
    slug: str | None = None,
    title: str | None = None,
    status: str = "draft",
) -> dict[str, str]:
    """扫描项目目录并在 brain/projects/<slug>.md 注册新项目记录，拒绝覆盖已有记录。"""
    if status not in ("draft", "active"):
        raise ValueError("status 必须是 draft 或 active")
    resolved_brain = Path(brain_root).resolve()
    if not resolved_brain.is_dir():
        raise ValueError(f"Brain 根目录不存在：{resolved_brain}")
    resolved_proj = _resolve_real_project_dir(project_root)

    chosen_slug = slug if slug is not None else slugify_project_name(resolved_proj.name)
    record_id, relative = target("project", chosen_slug)

    if title is not None:
        chosen_title = title.strip()
    else:
        chosen_title = _detect_readme_title(resolved_proj) or (resolved_proj.name[:120].strip() or chosen_slug)

    top_dirs = _detect_top_dirs(resolved_proj)
    agents_present = not linked(resolved_proj / "AGENTS.md") and (resolved_proj / "AGENTS.md").is_file()
    claude_present = not linked(resolved_proj / "CLAUDE.md") and (resolved_proj / "CLAUDE.md").is_file()
    skill_names = sorted(scan_skill_dir(resolved_proj, ".agents"))

    entry_notes = [
        f"AGENTS.md：{'存在' if agents_present else '缺失'}",
        f"CLAUDE.md：{'存在' if claude_present else '缺失'}",
    ]
    body_lines = [
        "## 项目概览",
        "",
        f"- 本地根目录：`{resolved_proj}`",
        f"- 顶层目录：{', '.join(top_dirs) if top_dirs else '无'}",
        f"- 入口规则文件：{'；'.join(entry_notes)}",
        f"- 项目内技能（`.agents/skills/`）：{', '.join(skill_names) if skill_names else '无'}",
        "",
        "## 备注",
        "",
        "由 `brainkit project init` 自动生成，请按需补充项目目标、架构约束与工作流说明。",
    ]
    body = "\n".join(body_lines) + "\n"

    today = date.today().isoformat()
    frontmatter_data: dict[str, Any] = {
        "id": record_id,
        "type": "project",
        "title": chosen_title,
        "status": status,
        "created": today,
        "updated": today,
        "confidence": "verified" if status == "active" else "unverified",
        "source": [{"kind": "file", "ref": str(resolved_proj)}],
        "root": str(resolved_proj),
        "tags": [],
    }
    text = (
        "---\n"
        + yaml.safe_dump(frontmatter_data, allow_unicode=True, sort_keys=False)
        + "---\n\n"
        + body
    )
    content = (text.rstrip() + "\n").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")

    apply_locked_record_create(resolved_brain, relative, content)

    return {
        "id": record_id,
        "path": relative,
        "root": str(resolved_proj),
        "status": status,
    }
