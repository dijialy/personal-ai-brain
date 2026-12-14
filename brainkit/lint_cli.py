"""lint 子命令。"""

import argparse
import json
import sys
from pathlib import Path

from brainkit.registry import load_registry
from brainkit.runner import run_lint


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="检查文件并报告新增违规")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--registry", type=Path)
    parser.add_argument("--rule", action="append")
    parser.add_argument("--changed", action="store_true")
    parser.add_argument("--base")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--no-baseline", action="store_true")
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        if not root.is_dir():
            raise ValueError(f"根目录不存在：{root}")
        if args.base and not args.changed:
            raise ValueError("--base 必须与 --changed 一起使用")
        changed, base = None, None
        if args.changed:
            from brainkit.baseline.git import changed_files

            changed, base = changed_files(root, args.base)
        registry = load_registry(args.registry or root / "registry/rules.yaml")
        result = run_lint(root, registry, args.rule, changed, base, not args.no_baseline)
        if args.format == "json":
            print(
                json.dumps(
                    {"version": 1, "violations": result.violations, "summary": result.summary},
                    ensure_ascii=False,
                )
            )
        else:
            for v in result.violations:
                print(f"{v['path']}:{v['line']}:{v['col']}: {v['rule']} [{v['state']}] {v['message']}")
            print(" ".join(f"{key}={value}" for key, value in result.summary.items()))
        return result.exit_code
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(f"Lint 失败：{exc}", file=sys.stderr)
        return 2
