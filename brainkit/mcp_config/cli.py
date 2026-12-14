"""管理客户端用户级 Brain MCP 配置的 CLI 入口。"""

from __future__ import annotations

import argparse
import json
import sys

from brainkit.mcp_config.config import (
    DEFAULT_SERVER_NAME,
    SUPPORTED_TARGETS,
    manage_mcp_configs,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brainkit mcp-config",
        description="检查或安全合并 Claude Code、Codex CLI 与 Antigravity 的 Brain MCP 配置",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只读检查各客户端配置状态")
    mode.add_argument("--write", action="store_true", help="备份后写入缺失项（配合 --force 更新差异项）")
    parser.add_argument("--root", help="Brain 仓库根目录（默认向上查找 brain.toml）")
    parser.add_argument("--target-root", help="替换用户家目录 ~（测试与沙箱隔离使用）")
    parser.add_argument("--python", help="显式指定 MCP 服务使用的 Python 解释器路径")
    parser.add_argument(
        "--targets",
        nargs="+",
        choices=SUPPORTED_TARGETS,
        help=f"仅处理指定客户端子集（默认全部：{', '.join(SUPPORTED_TARGETS)}）",
    )
    parser.add_argument(
        "--server-name",
        default=DEFAULT_SERVER_NAME,
        help=f"MCP 服务条目名称（默认：{DEFAULT_SERVER_NAME}）",
    )
    parser.add_argument("--force", action="store_true", help="与 --write 同用，允许更新已有差异条目")
    parser.add_argument(
        "--verify-runtime",
        action="store_true",
        help="额外探测目标 Python 解释器在仓库外无 PYTHONPATH 时能否导入 brainkit",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text", help="输出格式")
    return parser


def main(argv: list[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.check and args.force:
        parser.error("--force 只能与 --write 同用")

    try:
        result = manage_mcp_configs(
            root=args.root,
            target_root=args.target_root,
            python=args.python,
            targets=args.targets,
            server_name=args.server_name,
            write=args.write,
            force=args.force,
            verify_runtime=args.verify_runtime,
        )
    except (ValueError, OSError) as exc:
        print(f"MCP 配置管理失败：{exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False))
    else:
        for item in result["items"]:
            print(f"{item['status']} {item['target']} {item['format']} {item['path']} ({item['detail']})")
        runtime = result.get("runtime")
        if runtime is not None:
            rt_status = "ok" if runtime["ok"] else "fail"
            print(f"runtime {rt_status} {runtime['python']} ({runtime['detail']})")

    all_ok = all(item["status"] == "ok" for item in result["items"])
    runtime = result.get("runtime")
    if runtime is not None and not runtime["ok"]:
        all_ok = False
    return 0 if all_ok else 1
