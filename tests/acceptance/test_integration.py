"""Lead 的集成验收：全部任务合并后才会通过。"""

from __future__ import annotations

from tests.acceptance._util import REPO, run_cli


def test_repository_lints_clean():
    """仓库自身遵守自己的全部规则（含 REG-002：所有规则的正反样例都有效）。"""
    r = run_cli("lint", "--root", REPO)
    assert r.returncode == 0, r.stdout + r.stderr


def test_every_active_rule_has_an_implementation():
    r = run_cli("lint", "--root", REPO, "--rule", "REG-001")
    assert r.returncode == 0, r.stdout + r.stderr
