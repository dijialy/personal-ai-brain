"""验收测试共用工具（Lead 维护）。Worker 不改本文件，需要新工具时写在自己的测试文件里。"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
REGISTRY = REPO / "registry" / "rules.yaml"
REMOVE = object()  # 传给 record() 表示删除该字段

PREFIX = {"memory": "mem.", "knowledge": "kno.", "experience": "exp.", "project": "prj."}
DIRS = {
    "memory": "brain/memory",
    "knowledge": "brain/knowledge",
    "experience": "brain/experience",
    "project": "brain/projects",
}


def cli_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_cli(*args: Any, cwd: Path | None = None, input: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "brainkit", *map(str, args)],
        cwd=cwd or REPO,
        env=cli_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        input=input,
        timeout=180,
        check=False,
    )


def write(root: Path, rel: str, text: str | bytes) -> Path:
    """按原样写字节（str 用 UTF-8 编码，不做换行转换）。"""
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return p


def record_path(slug: str, type_: str = "memory") -> str:
    return f"{DIRS[type_]}/{slug}.md"


def record(slug: str, type_: str = "memory", body: str = "正文内容。\n", **fields: Any) -> str:
    """生成一条合法记录；用关键字参数覆盖字段，值为 REMOVE 时删除该字段。"""
    fm: dict[str, Any] = {
        "id": PREFIX[type_] + slug,
        "type": type_,
        "title": f"测试记录 {slug}",
        "status": "active",
        "created": "2026-12-01",
        "updated": "2026-12-02",
        "confidence": "verified",
        "source": [{"kind": "human", "ref": "验收测试"}],
    }
    if type_ == "experience":
        fm["applies_when"] = "测试时"
    if type_ == "project":
        fm["root"] = "E:/Example"
    for key, value in fields.items():
        if value is REMOVE:
            fm.pop(key, None)
        else:
            fm[key] = value
    head = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False)
    return f"---\n{head}---\n\n{body}"


def registry_rules(*prefixes: str) -> list[dict]:
    data = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))
    return [r for r in data["rules"] if r["id"].startswith(prefixes)]


def mini_registry(root: Path, *prefixes: str, skills: dict | None = None, extra: list[dict] = ()) -> Path:
    """把真实规则表里指定前缀的规则复制到 root/registry/rules.yaml，可附加自定义规则。"""
    rules = registry_rules(*prefixes) + list(extra)
    text = yaml.safe_dump(
        {"version": 1, "skills": skills or {}, "rules": rules}, allow_unicode=True, sort_keys=False
    )
    return write(root, "registry/rules.yaml", text)


def lint_json(root: Path, *extra: Any) -> tuple[subprocess.CompletedProcess, dict | None]:
    r = run_cli("lint", "--root", root, "--format", "json", *extra)
    data = json.loads(r.stdout) if r.stdout.strip() else None
    return r, data


def rules_fired(data: dict | None) -> set[str]:
    return {v["rule"] for v in (data or {}).get("violations", [])}


def run_rule(root: Path, rule_id: str) -> list:
    """不经过运行器，直接用 api.Context 调一条规则的检查函数（真实规则表里的定义）。"""
    from brainkit.api import Context, Rule

    spec = next(r for r in registry_rules(rule_id) if r["id"] == rule_id)
    rule = Rule.from_dict(spec)
    module_name, func_name = rule.check.split(":")
    func = getattr(importlib.import_module(module_name), func_name)
    return sorted(func(Context(root, rule)), key=lambda v: v.sort_key())


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=root, check=check, capture_output=True, text=True, encoding="utf-8"
    )


def git_init(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    for key, value in [
        ("user.name", "brain-test"),
        ("user.email", "brain-test@example.invalid"),
        ("core.autocrlf", "false"),
        ("commit.gpgsign", "false"),
    ]:
        git(root, "config", key, value)


def commit_all(root: Path, message: str = "test") -> subprocess.CompletedProcess:
    git(root, "add", "-A")
    return git(root, "commit", "-q", "-m", message, check=False)
