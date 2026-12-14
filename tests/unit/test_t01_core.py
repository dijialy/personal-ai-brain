"""T01 边界回归：计数、完整上下文、异常和 Git 文件集合。"""

import hashlib
from dataclasses import replace

import pytest

from brainkit.api import Violation
from brainkit.baseline import fingerprint, load_baseline, save_baseline
from brainkit.baseline.git import changed_files
from brainkit.registry import Registry, load_registry
from brainkit.runner import run_lint
from tests.acceptance._util import (
    REPO,
    commit_all,
    git,
    git_init,
    mini_registry,
    run_cli,
    run_rule,
    write,
)


@pytest.mark.parametrize("rule_id", ["FMT-001", "LNT-001"])
def test_fixture_roots(rule_id):
    """每个样例都是独立根，只执行其所属规则。"""
    for kind in ("pass", "fail"):
        cases = sorted((REPO / "tests/rules" / rule_id / kind).iterdir())
        assert cases
        for case in cases:
            violations = run_rule(case, rule_id)
            assert bool(violations) == (kind == "fail"), case


def test_fingerprint_contract():
    value = "FMT-001\0brain/memory/a.md\0encoding"
    assert (
        fingerprint("FMT-001", "brain/memory/a.md", "encoding")
        == (hashlib.sha256(value.encode()).hexdigest()[:16])
    )


def test_count_order_stale_and_prune(tmp_path, monkeypatch):
    registry = load_registry(mini_registry(tmp_path, "FMT-"))
    rule = registry.rules[0]
    from brainkit.checks import fmt

    hits = [Violation(rule.id, "brain/memory/a.md", line, 1, "测试违规", "same") for line in (9, 2, 5)]
    monkeypatch.setattr(fmt, "check_encoding", lambda ctx: hits)
    fp = fingerprint(rule.id, "brain/memory/a.md", "same")
    entry = {"rule": rule.id, "path": "brain/memory/a.md", "key": "same", "fingerprint": fp, "count": 2}
    save_baseline(tmp_path, [entry])
    result = run_lint(tmp_path, registry)
    assert [(v["line"], v["state"]) for v in result.violations] == [
        (2, "baseline"),
        (5, "baseline"),
        (9, "new"),
    ]
    assert result.exit_code == 1
    hits[:] = hits[:1]
    assert run_lint(tmp_path, registry).summary == {"new": 0, "baseline": 1, "stale": 1}
    from brainkit.baseline.cli import main

    assert main(["prune", "--root", str(tmp_path)]) == 0
    assert load_baseline(tmp_path) == [{**entry, "count": 1}]


def test_changed_keeps_full_context_and_always_reports(tmp_path, monkeypatch):
    registry = load_registry(mini_registry(tmp_path, "FMT-"))
    write(tmp_path, "brain/memory/unchanged.md", "正文\n")
    write(tmp_path, "brain/memory/changed.md", "正文\n")
    from brainkit.checks import fmt

    def check(ctx):
        assert ctx.files == ["brain/memory/changed.md", "brain/memory/unchanged.md", "registry/rules.yaml"]
        return [Violation(ctx.rule.id, "brain/memory/unchanged.md", 1, 1, "跨文件违规", "test")]

    monkeypatch.setattr(fmt, "check_encoding", check)
    assert run_lint(tmp_path, registry, changed={"brain/memory/changed.md"}).violations == []
    always = Registry(registry.path, registry.raw, [replace(registry.rules[0], report="always")])
    result = run_lint(tmp_path, always, changed=set())
    assert len(result.violations) == 1 and result.exit_code == 1


def test_rule_exceptions_report_id(tmp_path, monkeypatch, capsys):
    mini_registry(tmp_path, "FMT-")
    from brainkit.checks import fmt
    from brainkit.lint_cli import main

    def broken(ctx):
        raise LookupError("测试检查失败")

    monkeypatch.setattr(fmt, "check_encoding", broken)
    assert main(["--root", str(tmp_path)]) == 2
    assert "FMT-001" in capsys.readouterr().err


def test_missing_check_and_unknown_rule(tmp_path):
    path = mini_registry(tmp_path, "FMT-")
    text = path.read_bytes().decode().replace("check_encoding", "missing_check")
    path.write_bytes(text.encode())
    result = run_cli("lint", "--root", tmp_path)
    assert result.returncode == 2 and "FMT-001" in result.stderr
    result = run_cli("lint", "--root", tmp_path, "--rule", "XXX-999")
    assert result.returncode == 2 and "XXX-999" in result.stderr


def test_purity_ast_aliases_and_relative_imports(tmp_path):
    write(tmp_path, "brainkit/checks/good.py", 'from . import fmt\nvalue = "import socket"\n')
    write(
        tmp_path,
        "brainkit/checks/bad.py",
        "import re, socket as net\nfrom http.client import HTTPConnection\n",
    )
    hits = run_rule(tmp_path, "LNT-001")
    assert [(v.line, v.key) for v in hits] == [(1, "socket"), (2, "http.client")]


def test_changed_unicode_paths_and_deletions(tmp_path):
    git_init(tmp_path)
    write(tmp_path, "brain/memory/删除.md", "正文\n")
    assert commit_all(tmp_path).returncode == 0
    git(tmp_path, "rm", "brain/memory/删除.md")
    write(tmp_path, "brain/memory/中文 空格.md", "正文\n")
    git(tmp_path, "add", "brain/memory/中文 空格.md")
    write(tmp_path, "brain/memory/未跟踪.md", "正文\n")
    paths, base = changed_files(tmp_path, "HEAD")
    assert paths == {"brain/memory/中文 空格.md", "brain/memory/未跟踪.md"}
    assert base
    with pytest.raises(ValueError, match="base"):
        changed_files(tmp_path, "missing-ref")
    with pytest.raises(ValueError, match="根目录"):
        changed_files(tmp_path / "brain", None)


def test_ratchet_count_growth(tmp_path):
    git_init(tmp_path)
    mini_registry(tmp_path, "BAS-")
    entry = {"rule": "FMT-001", "path": "brain/a.md", "key": "encoding", "count": 1}
    entry["fingerprint"] = fingerprint(entry["rule"], entry["path"], entry["key"])
    save_baseline(tmp_path, [entry])
    assert commit_all(tmp_path).returncode == 0
    save_baseline(tmp_path, [{**entry, "count": 2}])
    result = run_cli("lint", "--root", tmp_path, "--changed", "--base", "HEAD")
    assert result.returncode == 1 and "BAS-001 [new]" in result.stdout


def test_malformed_baseline_and_registry(tmp_path):
    mini_registry(tmp_path, "FMT-")
    write(tmp_path, ".brain/baseline.json", '{"version": 1, "entries": [{"count": -1}]}')
    assert run_cli("lint", "--root", tmp_path).returncode == 2
    write(tmp_path, "registry/rules.yaml", "rules: [\n")
    assert run_cli("lint", "--root", tmp_path).returncode == 2
