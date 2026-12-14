"""安装带所有权标记的 pre-commit。"""

import argparse
import shlex
import sys
from pathlib import Path

import brainkit
from brainkit.baseline.git import require_git, require_root


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="安装增量 Lint 提交钩子")
    parser.add_argument("command", choices=("install",))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        require_root(root)
        hook = Path(require_git(root, "rev-parse", "--git-path", "hooks/pre-commit").strip())
        if not hook.is_absolute():
            hook = root / hook
        if hook.exists() and b"# brainkit-hook" not in hook.read_bytes().splitlines():
            raise ValueError("已有其他 pre-commit，拒绝覆盖；请手工合并")
        package_root = Path(brainkit.__file__).resolve().parent.parent.as_posix()
        python = Path(sys.executable).resolve().as_posix()

        # 总是单引号包住路径，并正确处理路径中的单引号。
        def quote(path):
            return "'" + path.replace("'", "'\"'\"'") + "'"

        script = (
            "#!/bin/sh\n# brainkit-hook\n"
            f"export PYTHONPATH={quote(package_root)}\n"
            f"exec {quote(python)} -m brainkit lint --changed --base HEAD\n"
        )
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_bytes(script.encode("utf-8"))
        hook.chmod(hook.stat().st_mode | 0o111)
        print(f"已安装提交钩子：{shlex.quote(hook.as_posix())}")
        return 0
    except (OSError, ValueError) as exc:
        print(f"钩子安装失败：{exc}", file=sys.stderr)
        return 2
