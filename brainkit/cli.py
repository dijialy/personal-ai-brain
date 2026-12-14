"""命令行分发。契约文件（Lead 维护）：每个子命令由各自任务的模块实现 `main(argv: list[str]) -> int`。"""

from __future__ import annotations

import importlib
import sys

SUBCOMMANDS = {
    "lint": "brainkit.lint_cli",  # T01
    "baseline": "brainkit.baseline.cli",  # T01
    "hooks": "brainkit.baseline.hooks",  # T01
    "gen": "brainkit.gen.cli",  # T04
    "mcp": "brainkit.mcp.server",  # T05
    "promote": "brainkit.mcp.promote",  # T05
    "review": "brainkit.mcp.review",  # 逐条按键审核草稿
    "project": "brainkit.project.cli",  # 项目上下文与跨客户端桥接
    "mcp-config": "brainkit.mcp_config.cli",  # 三端用户级 MCP 配置管理
    "setup": "brainkit.setup_cli",  # 一键三端接入与握手自检
}

USAGE = f"""用法：python -m brainkit <子命令> [参数]

常用只读命令
  python -m brainkit setup --check                检查三端配置并测试 MCP 连接
  python -m brainkit project list                 列出项目和关联记录数
  python -m brainkit project context . --compact  查看当前项目摘要
  python -m brainkit lint                         检查记录和规则

全部子命令：{' '.join(SUBCOMMANDS)}
使用 python -m brainkit <子命令> --help 查看参数。"""


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(USAGE)
        return 0 if args else 2
    name, rest = args[0], args[1:]
    module_name = SUBCOMMANDS.get(name)
    if module_name is None:
        print(f"未知子命令：{name}\n{USAGE}", file=sys.stderr)
        return 2
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name and module_name.startswith(exc.name):
            print(f"子命令 {name} 尚未实现（缺少模块 {module_name}）", file=sys.stderr)
            return 2
        raise
    return int(module.main(rest) or 0)
