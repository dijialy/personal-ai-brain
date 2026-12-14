"""交互式逐条审核草稿，并与 promote 共用摘要展示及加锁状态变更逻辑。"""

import argparse
import sys
from datetime import date
from pathlib import Path

from brainkit.mcp.records import (
    DraftSnapshot,
    ValidationReport,
    build_status_transition_bytes,
    list_draft_snapshots,
    resolve_root,
)
from brainkit.mcp.tx import apply_locked_record_update

DEFAULT_DEPRECATED_REASON = "审核未通过"
_BODY_MAX_LINES = 6
_BODY_MAX_CHARS = 300


def _summarize_body(
    body: str, *, max_lines: int = _BODY_MAX_LINES, max_chars: int = _BODY_MAX_CHARS
) -> tuple[list[str], bool]:
    non_empty = [line.strip() for line in body.splitlines() if line.strip()]
    if not non_empty:
        return ["（空）"], False
    selected: list[str] = []
    total_chars = 0
    truncated = False
    for idx, line in enumerate(non_empty):
        if idx >= max_lines:
            truncated = True
            break
        remaining = max_chars - total_chars
        if remaining <= 0:
            truncated = True
            break
        if len(line) > remaining:
            selected.append(line[:remaining].rstrip() + "…")
            truncated = True
            break
        selected.append(line)
        total_chars += len(line)
    return selected, truncated


def format_record_summary(
    snapshot: DraftSnapshot, *, index: int | None = None, total: int | None = None
) -> str:
    """格式化待审核草稿摘要，供 review 与 promote 终端展示。"""
    lines = ["=" * 60]
    if index is not None and total is not None:
        lines.append(f"[{index}/{total}] 待审核草稿")
    lines.extend(
        [
            f"标题：{snapshot.title or '（无）'}",
            f"ID：{snapshot.id}",
            f"类型：{snapshot.type or '（未知）'}",
            f"更新日期：{snapshot.updated or '（无）'}",
            f"路径：{snapshot.path}",
        ]
    )
    if snapshot.sources:
        lines.append("来源：")
        for source in snapshot.sources:
            lines.append(f"  - {source}")
    else:
        lines.append("来源：（无）")

    excerpt_lines, truncated = _summarize_body(snapshot.body)
    lines.append("正文摘要：")
    for line in excerpt_lines:
        lines.append(f"  {line}")
    if truncated:
        lines.append("  （正文较长，已截断）")
    return "\n".join(lines)


def promote_snapshot(root: Path, relative: str, reviewed_bytes: bytes) -> ValidationReport:
    """持写锁将已审阅的草稿原子升级为 active。"""
    return apply_locked_record_update(
        root,
        relative,
        reviewed_bytes,
        lambda raw: build_status_transition_bytes(
            raw, new_status="active", updated_iso=date.today().isoformat()
        ),
        require_change=True,
    )


def deprecate_snapshot(root: Path, relative: str, reviewed_bytes: bytes, reason: str) -> ValidationReport:
    """持写锁将已审阅的草稿原子标记为 deprecated 并写入废弃原因。"""
    return apply_locked_record_update(
        root,
        relative,
        reviewed_bytes,
        lambda raw: build_status_transition_bytes(
            raw,
            new_status="deprecated",
            updated_iso=date.today().isoformat(),
            deprecated_reason=reason,
        ),
        require_change=True,
    )


def print_warnings(report: ValidationReport) -> None:
    """把校验放行的警告逐条输出到标准错误。"""
    for warning in report.warnings:
        print(
            f"警告：{warning.path}:{warning.line}:{warning.col}: {warning.rule} {warning.message}",
            file=sys.stderr,
        )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="交互式逐条审核草稿记录")
    parser.add_argument("--root")
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        print("review 只能由 human 在交互式终端运行，拒绝非 TTY 输入", file=sys.stderr)
        return 2
    try:
        root = resolve_root(args.root)
        drafts = list_draft_snapshots(root)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(f"审核失败：{exc}", file=sys.stderr)
        return 2

    if not drafts:
        print("当前没有待审核的草稿记录。")
        return 0

    promoted = deprecated = skipped = failed = 0
    total = len(drafts)
    quit_requested = False

    for index, (relative, reviewed_bytes, snapshot) in enumerate(drafts, start=1):
        print(format_record_summary(snapshot, index=index, total=total))
        while True:
            try:
                choice = input("操作 [y] 升级 / [d] 废弃 / [s] 跳过 / [q] 退出：").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("已退出审核。")
                quit_requested = True
                break

            if choice == "y":
                try:
                    report = promote_snapshot(root, relative, reviewed_bytes)
                    print_warnings(report)
                    print(f"已升级：{snapshot.id}")
                    promoted += 1
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    print(f"升级失败（{snapshot.id}）：{exc}", file=sys.stderr)
                    failed += 1
                break

            if choice == "d":
                try:
                    raw_reason = input("废弃原因（回车默认“审核未通过”）：")
                except (EOFError, KeyboardInterrupt):
                    print("已退出审核。")
                    quit_requested = True
                    break
                reason = raw_reason.strip() or DEFAULT_DEPRECATED_REASON
                try:
                    report = deprecate_snapshot(root, relative, reviewed_bytes, reason)
                    print_warnings(report)
                    print(f"已废弃：{snapshot.id}（原因：{reason}）")
                    deprecated += 1
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    print(f"废弃失败（{snapshot.id}）：{exc}", file=sys.stderr)
                    failed += 1
                break

            if choice == "s":
                print(f"已跳过：{snapshot.id}")
                skipped += 1
                break

            if choice == "q":
                print("已退出审核。")
                quit_requested = True
                break

            print("请输入 y、d、s 或 q。")

        if quit_requested:
            break

    print(f"审核结束：升级 {promoted}，废弃 {deprecated}，跳过 {skipped}，失败 {failed}")
    return 2 if failed > 0 else 0
