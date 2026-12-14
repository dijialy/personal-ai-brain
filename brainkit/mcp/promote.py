"""要求人工在交互式终端确认后升级草稿。"""

import argparse
import sys

from brainkit.mcp.records import read_record_snapshot, resolve_root
from brainkit.mcp.review import format_record_summary, print_warnings, promote_snapshot


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="人工确认并将草稿升级为 active")
    parser.add_argument("id")
    parser.add_argument("--root")
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        print("promote 只能由 human 在交互式终端运行，拒绝非 TTY 输入", file=sys.stderr)
        return 2
    try:
        root = resolve_root(args.root)
        relative, reviewed_bytes, snapshot = read_record_snapshot(root, args.id)
        if snapshot.status != "draft":
            raise ValueError("仅允许把 draft 记录升级为 active")
        print(format_record_summary(snapshot))
        answer = input(f"确认将 {args.id} 升级为 active？[y/N]：")
        if answer.strip().lower() != "y":
            raise ValueError("已取消升级，未修改记录")
        report = promote_snapshot(root, relative, reviewed_bytes)
        print_warnings(report)
        print(f"已升级：{args.id}")
        return 0
    except (OSError, ValueError, TypeError, RuntimeError, EOFError) as exc:
        print(f"升级失败：{exc}", file=sys.stderr)
        return 2
