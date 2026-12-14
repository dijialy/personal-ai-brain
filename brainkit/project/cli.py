"""项目上下文、技能同步与注册子命令 CLI。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from brainkit.mcp.records import ReadError, resolve_root
from brainkit.project.context import build_project_context, list_projects
from brainkit.project.sync import init_project_record, sync_project

_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SYNC_OK_STATUSES = frozenset({"ok", "orphan", "skipped_no_agents"})


def _classify_context_target(target_arg: str) -> tuple[str | None, str | None]:
    if target_arg.startswith("prj."):
        return target_arg, None
    if target_arg in (".", "..") or "/" in target_arg or "\\" in target_arg:
        return None, str(Path(target_arg).resolve())
    candidate = Path(target_arg)
    if candidate.exists():
        return None, str(candidate.resolve())
    if len(target_arg) <= 64 and _SLUG_RE.fullmatch(target_arg) is not None:
        return target_arg, None
    return None, str(candidate.resolve())


def _print_list_text(data: dict[str, Any]) -> None:
    projects = data["projects"]
    if not projects:
        print("暂无已注册项目。")
    else:
        for p in projects:
            root_note = p["root"] or "无根目录"
            if p["root"] and not p["root_exists"]:
                root_note += "（目录不存在）"
            print(
                f"{p['id']} [{p['status']}] {p['title']} | "
                f"记录 {p['record_count']}（active {p['active_count']} / draft {p['draft_count']}）| "
                f"技能 {p['skill_count']} | {root_note}"
            )
    if data.get("partial"):
        print(f"提示：扫描存在部分异常：{data['diagnostics']}")


def _print_context_text(data: dict[str, Any]) -> None:
    if not data["matched"]:
        print(data["hint"])
        if data.get("compact"):
            print(f"已注册 {data['available_projects_total']} 个项目，可用 python -m brainkit project list 查看。")
        avail = data.get("available_projects") or []
        if avail:
            print("已注册项目：")
            for p in avail:
                print(f"- {p['id']} [{p['status']}] {p['title']} ({p['root'] or '无根目录'})")
        if data.get("partial"):
            print(f"提示：扫描存在部分异常：{data['diagnostics']}")
        return

    prj = data["project"]
    root_note = prj["root"] or "无"
    if prj["root"] and not prj["root_exists"]:
        root_note += "（目录不存在）"
    print(f"项目：{prj['id']} [{prj['status']}] {prj['title']}")
    print(f"目录：{root_note}")
    print(data["authority_note"])

    entry_files = data.get("entry_files")
    if entry_files:
        print("\n入口文件：")
        for entry in entry_files:
            print(f"- {entry['path']} ({entry['kind']}): {entry['status']}")

    skills = data["skills"]
    print(f"\n项目技能（{len(skills)}）：")
    if not skills:
        print("- 无")
    else:
        for skill in skills:
            if data.get("compact"):
                print(f"- {skill['name']} {skill['path']}")
                continue
            clients = ", ".join(skill["clients"])
            desc = f" — {skill['description']}" if skill["description"] else ""
            print(f"- {skill['name']} [{clients}] {skill['path']}{desc}")

    records = data["records"]
    print(f"\n关联记录（显示 {len(records)} / 共 {data['records_total']}）：")
    if not records:
        print("- 无")
    else:
        for rec in records:
            updated = rec["updated"] or "无日期"
            print(f"- {rec['id']} [{rec['status']}/{rec['type']}] {rec['title']} ({updated})")
    if data.get("partial"):
        print(f"\n提示：扫描存在部分异常：{data['diagnostics']}")


def _cmd_list(args: argparse.Namespace) -> int:
    brain_root = resolve_root(args.root)
    data = list_projects(brain_root)
    if args.format == "json":
        print(json.dumps(data, ensure_ascii=False))
    else:
        _print_list_text(data)
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    brain_root = resolve_root(args.root)
    project_arg, cwd_arg = _classify_context_target(args.target)
    data = build_project_context(
        brain_root,
        project=project_arg,
        cwd=cwd_arg,
        include_drafts=args.include_drafts,
        limit=args.limit,
        compact=args.compact,
    )
    if args.format == "json":
        print(json.dumps(data, ensure_ascii=False))
    else:
        _print_context_text(data)
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    items = sync_project(Path(args.project_root), write=args.write)
    if args.format == "json":
        print(json.dumps({"version": 1, "items": items}, ensure_ascii=False))
    else:
        for item in items:
            print(f"{item['status']} {item['kind']} {item['name']} {item['path']}")
    return 0 if all(item["status"] in _SYNC_OK_STATUSES for item in items) else 1


def _cmd_init(args: argparse.Namespace) -> int:
    brain_root = resolve_root(args.root)
    result = init_project_record(
        brain_root,
        Path(args.project_root),
        slug=args.slug,
        title=args.title,
        status=args.status,
    )
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"已注册项目：{result['id']} -> {result['path']}（status={result['status']}）")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brainkit project",
        description="管理已注册项目：列举、聚合上下文、同步客户端桥接与初始化注册",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_list = sub.add_parser("list", help="列出所有已注册项目")
    p_list.add_argument("--root", help="Brain 仓库根目录")
    p_list.add_argument("--format", choices=("text", "json"), default="text")
    p_list.set_defaults(handler=_cmd_list)

    p_ctx = sub.add_parser("context", help="聚合单个项目的记录、技能与入口文件状态")
    p_ctx.add_argument("target", nargs="?", default=".", help="项目 id、slug 或本地路径（默认当前目录）")
    p_ctx.add_argument("--root", help="Brain 仓库根目录")
    drafts = p_ctx.add_mutually_exclusive_group()
    drafts.add_argument(
        "--include-drafts",
        dest="include_drafts",
        action="store_true",
        default=True,
        help="包含草稿记录（默认）",
    )
    drafts.add_argument(
        "--no-drafts",
        dest="include_drafts",
        action="store_false",
        help="仅返回 active 记录",
    )
    p_ctx.add_argument("--limit", type=int, default=20, help="最多返回的关联记录数（上限 50）")
    p_ctx.add_argument("--compact", action="store_true", help="只列摘要，省略正文、技能描述和桥接检查")
    p_ctx.add_argument("--format", choices=("text", "json"), default="text")
    p_ctx.set_defaults(handler=_cmd_context)

    p_sync = sub.add_parser("sync", help="检查或同步项目级 CLAUDE.md 与 .claude/skills 桥接")
    p_sync.add_argument("project_root", nargs="?", default=".", help="项目根目录（默认当前目录）")
    mode = p_sync.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只读检查桥接状态")
    mode.add_argument("--write", action="store_true", help="安全写入缺失或过期的桥接")
    p_sync.add_argument("--format", choices=("text", "json"), default="text")
    p_sync.set_defaults(handler=_cmd_sync)

    p_init = sub.add_parser("init", help="在 Brain 中注册新项目记录")
    p_init.add_argument("project_root", nargs="?", default=".", help="项目根目录（默认当前目录）")
    p_init.add_argument("--root", help="Brain 仓库根目录")
    p_init.add_argument("--slug", help="自定义项目 slug（默认按目录名生成）")
    p_init.add_argument("--title", help="自定义项目标题（默认读取 README.md 一级标题或目录名）")
    p_init.add_argument("--status", choices=("draft", "active"), default="draft", help="初始记录状态")
    p_init.add_argument("--format", choices=("text", "json"), default="text")
    p_init.set_defaults(handler=_cmd_init)

    return parser


def main(argv: list[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (ReadError, ValueError, OSError, RuntimeError) as exc:
        print(f"项目操作失败：{exc}", file=sys.stderr)
        return 2
