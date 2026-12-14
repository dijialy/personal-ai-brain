"""建立和收缩基线。"""

import argparse
import sys
from pathlib import Path

from brainkit.baseline import (
    BASELINE_PATH,
    entries_from_violations,
    load_baseline,
    save_baseline,
)
from brainkit.registry import load_registry
from brainkit.runner import run_lint


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="建立或收缩违规基线")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="建立基线")
    init.add_argument("--root", type=Path, default=Path.cwd())
    init.add_argument("--force", action="store_true")
    prune = commands.add_parser("prune", help="删除已修复的基线次数")
    prune.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        exists = (root / BASELINE_PATH).exists()
        if args.command == "init" and exists and not args.force:
            raise ValueError("基线已存在；仅 human 可使用 --force 重建")
        if args.command == "prune" and not exists:
            raise ValueError("基线不存在，请先建立基线")
        if args.command == "init" and args.force:
            print("警告：--force 仅供 human 重建基线，会覆盖存量记录", file=sys.stderr)
        registry = load_registry(root / "registry/rules.yaml")
        result = run_lint(root, registry, use_baseline=False)
        entries = entries_from_violations(result.violations)
        if args.command == "prune":
            current = {e["fingerprint"]: e["count"] for e in entries}
            entries = [
                {**e, "count": min(e["count"], current[e["fingerprint"]])}
                for e in load_baseline(root)
                if e["fingerprint"] in current
            ]
        save_baseline(root, entries)
        print(f"已{'建立' if args.command == 'init' else '收缩'}基线：{len(entries)} 个指纹")
        return 0
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(f"基线操作失败：{exc}", file=sys.stderr)
        return 2
