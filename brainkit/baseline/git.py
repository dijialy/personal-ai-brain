"""增量模式所需的 Git 读取，所有子进程集中在此包。"""

import subprocess
from pathlib import Path


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", check=False
    )


def require_git(root: Path, *args: str) -> str:
    result = git(root, *args)
    if result.returncode:
        raise ValueError(f"Git 读取失败（{' '.join(args)}）：{result.stderr.strip()}")
    return result.stdout


def require_root(root: Path) -> None:
    top = require_git(root, "rev-parse", "--show-toplevel").strip()
    if Path(top).resolve() != root.resolve():
        raise ValueError("--changed 和 hooks install 必须指定 Git 仓库根目录")


def changed_files(root: Path, base: str | None) -> tuple[set[str], str | None]:
    require_root(root)
    if base is not None:
        ref = git(root, "rev-parse", "--verify", f"{base}^{{commit}}")
        if ref.returncode:
            # 只有空仓库的 HEAD 可以省略；拼错的引用仍应报错。
            unborn = git(root, "rev-parse", "--verify", "HEAD")
            symbolic = git(root, "symbolic-ref", "-q", "HEAD")
            if base == "HEAD" and unborn.returncode and symbolic.returncode == 0:
                base = None
            else:
                raise ValueError(f"无法解析 base 引用：{base}")
        else:
            base = ref.stdout.strip()
    commands = [
        ("diff", "--name-only", "--diff-filter=d", "-z", "--cached"),
        ("diff", "--name-only", "--diff-filter=d", "-z"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    ]
    if base is not None:
        commands.insert(0, ("diff", "--name-only", "--diff-filter=d", "-z", f"{base}...HEAD"))
    paths = set()
    for command in commands:
        paths.update(p for p in require_git(root, *command).split("\0") if p)
    return {p for p in paths if (root / p).is_file()}, base


def show_file(root: Path, ref: str, path: str) -> str | None:
    # 先列树区分文件缺失与 Git 读取错误，避免把任意失败当作首次建立基线。
    present = require_git(root, "ls-tree", "-z", ref, "--", path)
    if not present:
        return None
    return require_git(root, "show", f"{ref}:{path}")
